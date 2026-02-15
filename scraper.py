import time
import json
import logging
from dataclasses import dataclass, field, asdict
from typing import Optional

from scrapling.fetchers import StealthyFetcher

log = logging.getLogger("scraper")

# --- Constants ---

MIN_ADS = 10
MAX_ADS = 1000
DEFAULT_ADS = 400
DEFAULT_TIMEOUT_MS = 120_000
SCROLL_DELAY_MS = 2_000
MAX_STALE_SCROLLS = 5

AD_CONTAINER_SELECTOR = "div.x1plvlek.xryxfnj.x1gzqxud.x178xt8z.x1lun4ml"


# --- Data types ---

@dataclass
class ScrapedAd:
    libraryId: str
    assetType: str  # "image" | "video"
    assetUrl: Optional[str] = None
    thumbnailUrl: Optional[str] = None
    startDate: Optional[str] = None
    endDate: Optional[str] = None
    lowImpressionCount: bool = False
    impressions: Optional[str] = None


@dataclass
class ScrapeResult:
    success: bool
    ads: list = field(default_factory=list)
    totalFound: int = 0
    errors: list = field(default_factory=list)
    durationMs: int = 0
    advertiserName: Optional[str] = None
    diagnostics: list = field(default_factory=list)
    blockedRequests: list = field(default_factory=list)
    consoleErrors: list = field(default_factory=list)


# --- URL builder ---

def build_url(facebook_page_id: str) -> str:
    from urllib.parse import urlencode
    params = {
        "active_status": "active",
        "ad_type": "all",
        "country": "ALL",
        "is_targeted_country": "false",
        "media_type": "all",
        "search_type": "page",
        "sort_data[mode]": "total_impressions",
        "sort_data[direction]": "desc",
        "view_all_page_id": facebook_page_id,
    }
    return f"https://www.facebook.com/ads/library/?{urlencode(params)}"


# --- Combined JS: does EVERYTHING in one browser round-trip ---

JS_INIT = """
(delayMs) => {
    // Dismiss cookie consent
    let cookieResult = 'no_dialog';
    const btns = document.querySelectorAll('button, [role="button"]');
    for (const b of btns) {
        const t = (b.textContent || '').trim().toLowerCase();
        if (t.includes('allow all cookies') || t.includes('accept all') || t.includes('allow essential and optional cookies')) {
            b.click();
            cookieResult = 'dismissed';
            break;
        }
    }

    // Collect initial state
    const adContainers = document.querySelectorAll('div.x1plvlek.xryxfnj.x1gzqxud.x178xt8z.x1lun4ml');
    const allDivs = Array.from(document.querySelectorAll('div'));
    const pageText = document.body.innerText || '';
    const allButtons = Array.from(document.querySelectorAll('button, [role="button"]'));
    const seeMoreButton = allButtons.find(b => /see more|load more|show more/i.test(b.textContent || ''));

    // Advertiser name
    const advEl = document.querySelector('div.x8t9es0.x1ldc4aq.x1xlr1w8.x1cgboj8.x4hq6eo.xq9mrsl.x1yc453h.x1h4wwuj.xeuugli');
    const advertiserName = advEl ? (advEl.textContent || '').trim() || null : null;

    return {
        cookieResult,
        advertiserName,
        adCount: adContainers.length,
        hasSpinner: allDivs.some(d => d.getAttribute('role') === 'progressbar' || d.className.includes('loading')),
        hasRateLimit: pageText.includes('rate limit') || pageText.includes('Rate limit'),
        hasCaptcha: !!document.querySelector('iframe[src*="captcha"]') || pageText.includes('CAPTCHA'),
        hasLoginWall: pageText.includes('Log in') && pageText.includes('Create new account'),
        hasErrorMessage: pageText.includes('Something went wrong') || pageText.includes("content isn't available"),
        hasSeeMoreButton: seeMoreButton ? (seeMoreButton.textContent || '').trim() : null,
        scrollHeight: document.body.scrollHeight,
        title: document.title,
        url: window.location.href,
    };
}
"""

JS_SCROLL_AND_EXTRACT = """
(delayMs) => {
    return new Promise((resolve) => {
        const preHeight = document.body.scrollHeight;
        const prePos = window.scrollY;

        // Scroll to bottom
        window.scrollTo(0, document.body.scrollHeight);

        // Try clicking "See more"
        let clickedSeeMore = false;
        const allBtns = document.querySelectorAll('button, [role="button"]');
        for (const b of allBtns) {
            if (/^see more$/i.test((b.textContent || '').trim())) {
                b.click();
                clickedSeeMore = true;
                break;
            }
        }

        // Wait for content to load, then extract
        setTimeout(() => {
            const postHeight = document.body.scrollHeight;
            const postPos = window.scrollY;

            // Extract ads
            const adContainers = document.querySelectorAll('div.x1plvlek.xryxfnj.x1gzqxud.x178xt8z.x1lun4ml');
            const ads = [];

            adContainers.forEach((adCard) => {
                const libraryIdSpan = adCard.querySelector('span.x8t9es0.xw23nyj.xo1l8bm.x63nzvj.x108nfp6.xq9mrsl.x1h4wwuj.xeuugli');
                const libraryIdMatch = (libraryIdSpan?.textContent || '').match(/Library ID:[ ]*([0-9]+)/);
                const libraryId = libraryIdMatch ? libraryIdMatch[1] : null;
                if (!libraryId) return;

                const metadataSpans = Array.from(
                    adCard.querySelectorAll('span.x8t9es0.xw23nyj.xo1l8bm.x63nzvj.x108nfp6.xq9mrsl.x1h4wwuj.xeuugli')
                );
                let startDate = null;
                let endDate = null;

                const dateRangeSpan = metadataSpans.find(s =>
                    /[0-9]{1,2} [A-Za-z]{3} [0-9]{4} - [0-9]{1,2} [A-Za-z]{3} [0-9]{4}/.test(s.textContent || '')
                );
                if (dateRangeSpan?.textContent) {
                    const parts = dateRangeSpan.textContent.split(' - ');
                    if (parts.length === 2) { startDate = parts[0].trim(); endDate = parts[1].trim(); }
                } else {
                    const startSpan = metadataSpans.find(s =>
                        /Started running on [0-9]{1,2} [A-Za-z]{3} [0-9]{4}/.test(s.textContent || '')
                    );
                    if (startSpan?.textContent) {
                        const m = startSpan.textContent.match(/Started running on ([0-9]{1,2} [A-Za-z]{3} [0-9]{4})/);
                        startDate = m ? m[1] : null;
                    }
                }

                const allSpans = Array.from(adCard.querySelectorAll('span'));
                const lowImpressionCount = allSpans.some(s => (s.textContent || '').trim() === 'Low impression count');

                let impressions = null;
                const impSpan = allSpans.find(s => /Impressions:/.test(s.textContent || ''));
                if (impSpan) {
                    const m = (impSpan.textContent || '').match(/Impressions:[ ]*(.+)/);
                    impressions = m ? m[1].trim() : null;
                }
                if (!impressions) {
                    const countSpan = allSpans.find(s => /^<[0-9]+$/.test((s.textContent || '').trim()));
                    impressions = countSpan ? (countSpan.textContent || '').trim() : null;
                }

                const videoEl = adCard.querySelector('video');
                if (videoEl?.src) {
                    ads.push({ libraryId, assetType: 'video', assetUrl: videoEl.src, thumbnailUrl: videoEl.poster || null, startDate, endDate, lowImpressionCount, impressions });
                    return;
                }

                const images = Array.from(adCard.querySelectorAll('img'));
                const best = images
                    .filter(img => img.src && !img.src.includes('data:'))
                    .sort((a, b) => (b.naturalWidth * b.naturalHeight) - (a.naturalWidth * a.naturalHeight))[0];
                if (best?.src) {
                    ads.push({ libraryId, assetType: 'image', assetUrl: best.src, thumbnailUrl: null, startDate, endDate, lowImpressionCount, impressions });
                }
            });

            // Quick diagnostics
            const pageText = document.body.innerText || '';
            resolve({
                ads,
                adCount: ads.length,
                preHeight,
                postHeight,
                prePos,
                postPos,
                clickedSeeMore,
                hasRateLimit: pageText.includes('rate limit') || pageText.includes('Rate limit'),
            });
        }, delayMs);
    });
}
"""

JS_HYDRATION_CHECK = """
() => {
    const ads = document.querySelectorAll('div.x1plvlek.xryxfnj.x1gzqxud.x178xt8z.x1lun4ml');
    const allDivs = Array.from(document.querySelectorAll('div'));
    const hasSpinner = allDivs.some(d =>
        d.getAttribute('role') === 'progressbar' || d.className.includes('loading')
    );
    return { adCount: ads.length, hasSpinner };
}
"""

JS_COLLECT_DIAGNOSTICS = """
() => {
    const body = document.body;
    const adContainers = document.querySelectorAll('div.x1plvlek.xryxfnj.x1gzqxud.x178xt8z.x1lun4ml');
    const pageText = body.innerText || '';
    const allButtons = Array.from(document.querySelectorAll('button, [role="button"]'));
    const seeMoreButton = allButtons.find(b => /see more|load more|show more/i.test(b.textContent || ''));
    const allDivs = Array.from(document.querySelectorAll('div'));
    return {
        scrollHeight: body.scrollHeight,
        clientHeight: document.documentElement.clientHeight,
        scrollY: window.scrollY,
        adContainerCount: adContainers.length,
        hasRateLimit: pageText.includes('rate limit') || pageText.includes('Rate limit'),
        hasCaptcha: !!document.querySelector('iframe[src*="captcha"]') || pageText.includes('CAPTCHA'),
        hasLoginWall: pageText.includes('Log in') && pageText.includes('Create new account'),
        hasErrorMessage: pageText.includes('Something went wrong') || pageText.includes("content isn't available"),
        hasLoadingSpinner: allDivs.some(d => d.getAttribute('role') === 'progressbar' || d.className.includes('loading')),
        hasSeeMoreButton: seeMoreButton ? (seeMoreButton.textContent || '').trim() : null,
        title: document.title,
        url: window.location.href,
    };
}
"""


# --- Scraper ---

def scrape(facebook_page_id: str, ad_limit: int = DEFAULT_ADS) -> dict:
    start_time = time.time()
    limit = max(MIN_ADS, min(MAX_ADS, ad_limit))
    url = build_url(facebook_page_id)

    log.info(f"[scrape] Starting for {facebook_page_id} (limit: {limit})")

    state = {
        "ads": [],
        "advertiser_name": None,
        "diagnostics": [],
        "blocked_requests": [],
        "console_errors": [],
        "errors": [],
    }

    def page_action(page):
        nonlocal state
        action_start = time.time()

        def on_response(response):
            if response.status == 403:
                state["blocked_requests"].append(f"403: {response.url[:200]}")

        def on_console(msg):
            if msg.type == "error":
                state["console_errors"].append(msg.text)

        page.on("response", on_response)
        page.on("console", on_console)

        # --- Phase 1+2: Cookie + hydration (poll every 1s, not 2s) ---
        log.info("[scrape] Waiting for hydration...")
        hydrated = False
        for i in range(20):
            try:
                h = page.evaluate(JS_HYDRATION_CHECK)
                if i % 5 == 0 or (h["adCount"] > 0 and not h["hasSpinner"]):
                    log.info(f"[scrape] Hydration #{i}: {h['adCount']} ads, spinner: {h['hasSpinner']}")
                if h["adCount"] > 0 and not h["hasSpinner"]:
                    hydrated = True
                    break
            except Exception as e:
                log.warning(f"[scrape] Hydration error: {e}")
            page.wait_for_timeout(1000)

        if not hydrated:
            log.warning("[scrape] Hydration incomplete after 20s, continuing")

        # --- Phase 3: Init (cookie dismiss + diagnostics + advertiser) — ONE call ---
        log.info("[scrape] Collecting initial state...")
        init = {}
        try:
            init = page.evaluate(JS_INIT, SCROLL_DELAY_MS)
            state["advertiser_name"] = init["advertiserName"]
            state["diagnostics"].append({
                "label": "after-hydration",
                "adContainerCount": init["adCount"],
                "hasRateLimit": init["hasRateLimit"],
                "hasCaptcha": init["hasCaptcha"],
                "hasLoginWall": init["hasLoginWall"],
                "hasErrorMessage": init["hasErrorMessage"],
                "hasSeeMoreButton": init["hasSeeMoreButton"],
                "scrollHeight": init["scrollHeight"],
                "title": init["title"],
            })
            log.info(f"[scrape] Cookie: {init['cookieResult']}, Advertiser: {init['advertiserName']}, "
                     f"Ads: {init['adCount']}, RateLimit: {init['hasRateLimit']}, "
                     f"SeeMore: {init['hasSeeMoreButton']}")
        except Exception as e:
            log.error(f"[scrape] Init error: {e}")

        if init.get("cookieResult") == "dismissed":
            page.wait_for_timeout(500)

        # --- Phase 4: Scroll loop — ONE evaluate per iteration ---
        log.info(f"[scrape] Starting scroll loop (target: {limit})...")
        stale_count = 0
        prev_count = 0
        iteration = 0

        while True:
            elapsed = (time.time() - action_start) * 1000
            if elapsed > DEFAULT_TIMEOUT_MS:
                log.warning(f"[scrape] Timeout at {len(state['ads'])} ads ({elapsed:.0f}ms)")
                break

            iteration += 1

            # Single call: scroll + wait + extract — all inside the browser
            try:
                result = page.evaluate(JS_SCROLL_AND_EXTRACT, SCROLL_DELAY_MS)
            except Exception as e:
                log.error(f"[scrape] Scroll+extract error: {e}")
                state["errors"].append(str(e))
                break

            state["ads"] = result["ads"]
            count = result["adCount"]

            log.info(
                f"[scrape] #{iteration}: {count} ads (prev: {prev_count}, stale: {stale_count}/{MAX_STALE_SCROLLS}) | "
                f"height: {result['preHeight']}->{result['postHeight']}, "
                f"seeMore: {result['clickedSeeMore']}, rateLimit: {result['hasRateLimit']}"
            )

            if count >= limit:
                log.info(f"[scrape] Target reached: {count} >= {limit}")
                break

            if count == prev_count:
                stale_count += 1
                if stale_count >= MAX_STALE_SCROLLS:
                    log.info(f"[scrape] Stopping: {MAX_STALE_SCROLLS} stale scrolls at {count} ads")
                    break
            else:
                stale_count = 0

            prev_count = count

        # Final diagnostics — one call
        try:
            final = page.evaluate(JS_COLLECT_DIAGNOSTICS)
            final["label"] = "after-scrape-complete"
            state["diagnostics"].append(final)
        except Exception:
            pass

        log.info(f"[scrape] page_action done: {len(state['ads'])} ads in {(time.time() - action_start):.1f}s")

    # --- Execute ---
    try:
        log.info("[scrape] Launching StealthyFetcher...")
        response = StealthyFetcher.fetch(
            url,
            headless=True,
            network_idle=True,
            block_webrtc=True,
            hide_canvas=True,
            allow_webgl=True,
            page_action=page_action,
            timeout=60000,
        )
        log.info(f"[scrape] Fetcher returned status: {response.status}")
    except Exception as e:
        log.error(f"[scrape] Fetcher failed: {e}", exc_info=True)
        state["errors"].append(str(e))

    duration_ms = int((time.time() - start_time) * 1000)
    ads = state["ads"][:limit]
    collected = [asdict(ScrapedAd(**ad)) for ad in ads]
    success = len(collected) > 0 and not state["errors"]

    log.info(f"[scrape] DONE: success={success}, ads={len(collected)}, duration={duration_ms}ms")

    return asdict(ScrapeResult(
        success=success,
        ads=collected,
        totalFound=len(collected),
        errors=state["errors"],
        durationMs=duration_ms,
        advertiserName=state["advertiser_name"],
        diagnostics=state["diagnostics"],
        blockedRequests=state["blocked_requests"],
        consoleErrors=state["console_errors"],
    ))


# --- Diagnose ---

def diagnose(facebook_page_id: str) -> dict:
    start_time = time.time()
    url = build_url(facebook_page_id)

    log.info(f"[diagnose] Starting for {facebook_page_id}")

    state = {
        "page_diagnostics": {},
        "scroll_test": {},
        "js_state": {},
        "console_messages": [],
        "blocked_requests": [],
        "screenshot_b64": None,
    }

    def page_action(page):
        nonlocal state

        def on_console(msg):
            state["console_messages"].append({"type": msg.type, "text": msg.text[:500]})

        def on_response(response):
            if response.status == 403:
                state["blocked_requests"].append(f"403: {response.url[:200]}")

        page.on("console", on_console)
        page.on("response", on_response)

        # Cookie + settle
        try:
            page.evaluate("""() => {
                const btns = document.querySelectorAll('button, [role="button"]');
                for (const b of btns) {
                    const t = (b.textContent || '').trim().toLowerCase();
                    if (t.includes('allow all cookies') || t.includes('accept all')) { b.click(); return; }
                }
            }""")
        except Exception:
            pass
        page.wait_for_timeout(3000)

        # All diagnostics in one call
        log.info("[diagnose] Collecting diagnostics + scroll test...")
        try:
            result = page.evaluate("""
            (adSelector) => {
                return new Promise((resolve) => {
                    const body = document.body;
                    const pageText = body.innerText || '';
                    const scripts = Array.from(document.querySelectorAll('script[src]'));
                    const allButtons = Array.from(document.querySelectorAll('button, [role="button"]'));
                    const seeMore = allButtons.find(b => /see more|load more|show more/i.test(b.textContent || ''));
                    const allDivs = Array.from(document.querySelectorAll('div'));

                    const pageDiag = {
                        scrollHeight: body.scrollHeight,
                        clientHeight: document.documentElement.clientHeight,
                        scrollY: window.scrollY,
                        adContainerCount: document.querySelectorAll(adSelector).length,
                        hasRateLimit: pageText.includes('rate limit') || pageText.includes('Rate limit'),
                        hasCaptcha: !!document.querySelector('iframe[src*="captcha"]') || pageText.includes('CAPTCHA'),
                        hasLoginWall: pageText.includes('Log in') && pageText.includes('Create new account'),
                        hasErrorMessage: pageText.includes('Something went wrong'),
                        hasLoadingSpinner: allDivs.some(d => d.getAttribute('role') === 'progressbar'),
                        hasSeeMoreButton: seeMore ? seeMore.textContent.trim() : null,
                        title: document.title,
                    };

                    const jsState = {
                        totalScripts: scripts.length,
                        hasFbJs: scripts.some(s => (s.getAttribute('src') || '').includes('rsrc.php')),
                        bodyClassCount: body.className.split(' ').length,
                        htmlLang: document.documentElement.lang,
                    };

                    // Scroll test
                    const preAds = document.querySelectorAll(adSelector).length;
                    const preHeight = body.scrollHeight;
                    window.scrollTo({ top: body.scrollHeight, behavior: 'smooth' });

                    setTimeout(() => {
                        const postAds = document.querySelectorAll(adSelector).length;
                        const postHeight = body.scrollHeight;
                        const trulyLoaded = preAds > 0 ? postAds > preAds : postAds > 25;

                        resolve({
                            pageDiag,
                            jsState,
                            scrollTest: {
                                preScrollAds: preAds,
                                postScrollAds: postAds,
                                preScrollHeight: preHeight,
                                postScrollHeight: postHeight,
                                newAdsLoaded: postAds - preAds,
                                heightGrew: postHeight > preHeight,
                                verdict: trulyLoaded ? 'INFINITE_SCROLL_WORKING' : 'INFINITE_SCROLL_BROKEN',
                            },
                        });
                    }, 5000);
                });
            }
            """, AD_CONTAINER_SELECTOR)

            state["page_diagnostics"] = result["pageDiag"]
            state["js_state"] = result["jsState"]
            state["scroll_test"] = result["scrollTest"]
            log.info(f"[diagnose] Diag: {json.dumps(result['pageDiag'])}")
            log.info(f"[diagnose] JS: {json.dumps(result['jsState'])}")
            log.info(f"[diagnose] Scroll: {json.dumps(result['scrollTest'])}")
        except Exception as e:
            log.error(f"[diagnose] Diagnostics error: {e}")

        # Screenshot
        try:
            buf = page.screenshot(type="jpeg", quality=70, full_page=False)
            import base64
            state["screenshot_b64"] = base64.b64encode(buf).decode("utf-8")
            log.info(f"[diagnose] Screenshot: {len(buf)} bytes")
        except Exception as e:
            log.error(f"[diagnose] Screenshot error: {e}")

    try:
        response = StealthyFetcher.fetch(
            url,
            headless=True,
            network_idle=True,
            block_webrtc=True,
            hide_canvas=True,
            allow_webgl=True,
            page_action=page_action,
            timeout=60000,
        )
        log.info(f"[diagnose] Fetcher status: {response.status}")
    except Exception as e:
        log.error(f"[diagnose] Failed: {e}", exc_info=True)
        return {"error": str(e), "durationMs": int((time.time() - start_time) * 1000)}

    duration_ms = int((time.time() - start_time) * 1000)
    log.info(f"[diagnose] DONE in {duration_ms}ms")

    return {
        "pageDiagnostics": state["page_diagnostics"],
        "scrollTest": state["scroll_test"],
        "jsState": state["js_state"],
        "consoleMessages": state["console_messages"][-50:],
        "blockedRequests": state["blocked_requests"],
        "screenshot": state["screenshot_b64"],
        "durationMs": duration_ms,
    }
