import time
import re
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
DEFAULT_TIMEOUT_MS = 180_000
SCROLL_DELAY_MS = 3_000
MAX_STALE_SCROLLS = 10

AD_CONTAINER_SELECTOR = "div.x1plvlek.xryxfnj.x1gzqxud.x178xt8z.x1lun4ml"
ADVERTISER_NAME_SELECTOR = "div.x8t9es0.x1ldc4aq.x1xlr1w8.x1cgboj8.x4hq6eo.xq9mrsl.x1yc453h.x1h4wwuj.xeuugli"
METADATA_SPAN_SELECTOR = "span.x8t9es0.xw23nyj.xo1l8bm.x63nzvj.x108nfp6.xq9mrsl.x1h4wwuj.xeuugli"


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


# --- JS snippets executed inside the browser ---

JS_DISMISS_COOKIE = """
() => {
    const btns = document.querySelectorAll('button, [role="button"]');
    for (const b of btns) {
        const t = (b.textContent || '').trim().toLowerCase();
        if (t.includes('allow all cookies') || t.includes('accept all') || t.includes('allow essential and optional cookies')) {
            b.click();
            return 'dismissed';
        }
    }
    return 'no_dialog';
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

JS_EXTRACT_ADVERTISER = """
() => {
    const el = document.querySelector('div.x8t9es0.x1ldc4aq.x1xlr1w8.x1cgboj8.x4hq6eo.xq9mrsl.x1yc453h.x1h4wwuj.xeuugli');
    return el ? (el.textContent || '').trim() || null : null;
}
"""

JS_EXTRACT_ADS = """
() => {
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
            if (parts.length === 2) {
                startDate = parts[0].trim();
                endDate = parts[1].trim();
            }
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

    return ads;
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

JS_SCROLL_INFO = """
() => ({
    scrollHeight: document.body.scrollHeight,
    scrollY: window.scrollY,
    clientHeight: window.innerHeight
})
"""


# --- Scraper ---

def scrape(facebook_page_id: str, ad_limit: int = DEFAULT_ADS) -> dict:
    start_time = time.time()
    limit = max(MIN_ADS, min(MAX_ADS, ad_limit))
    url = build_url(facebook_page_id)
    diagnostics = []
    blocked_requests = []
    console_errors = []
    collected_ads = []
    advertiser_name = None
    errors = []

    log.info(f"[scrape] Starting for {facebook_page_id} (limit: {limit})")
    log.info(f"[scrape] URL: {url}")

    # State shared between outer scope and page_action callback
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

        # --- Listen for blocked requests and console errors ---
        def on_response(response):
            if response.status == 403:
                entry = f"403: {response.url[:200]}"
                state["blocked_requests"].append(entry)
                log.warning(f"[scrape] Blocked: {entry}")

        def on_console(msg):
            if msg.type == "error":
                state["console_errors"].append(msg.text)

        page.on("response", on_response)
        page.on("console", on_console)

        # --- Phase 1: Cookie consent ---
        log.info("[scrape] Phase 1: Dismissing cookie consent...")
        try:
            result = page.evaluate(JS_DISMISS_COOKIE)
            log.info(f"[scrape] Cookie consent: {result}")
            if result == "dismissed":
                page.wait_for_timeout(1000)
        except Exception as e:
            log.warning(f"[scrape] Cookie consent error: {e}")

        # --- Phase 2: Wait for React hydration ---
        log.info("[scrape] Phase 2: Waiting for React hydration...")
        hydrated = False
        for i in range(30):
            try:
                hydration = page.evaluate(JS_HYDRATION_CHECK)
                if i % 5 == 0 or (hydration["adCount"] > 0 and not hydration["hasSpinner"]):
                    log.info(f"[scrape] Hydration check #{i}: {hydration['adCount']} ads, spinner: {hydration['hasSpinner']}")
                if hydration["adCount"] > 0 and not hydration["hasSpinner"]:
                    log.info("[scrape] Hydration complete")
                    hydrated = True
                    break
            except Exception as e:
                log.warning(f"[scrape] Hydration check error: {e}")
            page.wait_for_timeout(2000)

        if not hydrated:
            log.warning("[scrape] Hydration did not complete within 60s, continuing")

        # Extra settle time
        page.wait_for_timeout(3000)

        # --- Phase 3: Collect initial diagnostics ---
        log.info("[scrape] Phase 3: Collecting diagnostics...")
        try:
            diag = page.evaluate(JS_COLLECT_DIAGNOSTICS)
            diag["label"] = "after-hydration"
            state["diagnostics"].append(diag)
            log.info(f"[scrape] Diagnostics: adContainerCount={diag['adContainerCount']}, "
                      f"hasRateLimit={diag['hasRateLimit']}, hasCaptcha={diag['hasCaptcha']}, "
                      f"hasLoginWall={diag['hasLoginWall']}, hasErrorMessage={diag['hasErrorMessage']}, "
                      f"hasSeeMoreButton={diag['hasSeeMoreButton']}, title={diag['title']}")
        except Exception as e:
            log.error(f"[scrape] Diagnostics error: {e}")

        # --- Phase 4: Extract advertiser name ---
        try:
            state["advertiser_name"] = page.evaluate(JS_EXTRACT_ADVERTISER)
            if state["advertiser_name"]:
                log.info(f"[scrape] Advertiser: \"{state['advertiser_name']}\"")
        except Exception as e:
            log.warning(f"[scrape] Advertiser name error: {e}")

        # --- Phase 5: Scroll loop ---
        log.info(f"[scrape] Phase 5: Starting scroll loop (target: {limit} ads)...")
        stale_scroll_count = 0
        previous_ad_count = 0
        scroll_iteration = 0

        while True:
            elapsed_ms = (time.time() - action_start) * 1000
            if elapsed_ms > DEFAULT_TIMEOUT_MS:
                log.warning(f"[scrape] Timeout reached at {len(state['ads'])} ads ({elapsed_ms:.0f}ms)")
                break

            scroll_iteration += 1

            # Get pre-scroll state
            try:
                pre = page.evaluate(JS_SCROLL_INFO)
            except Exception as e:
                log.error(f"[scrape] Pre-scroll info error: {e}")
                break

            # Scroll to bottom
            page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")

            # Click "See more" if visible
            try:
                see_more = page.locator('button:has-text("See more"), [role="button"]:has-text("See more")').first
                if see_more.is_visible(timeout=500):
                    see_more.click()
                    log.info(f"[scrape] Clicked 'See more' on scroll #{scroll_iteration}")
                    page.wait_for_timeout(1000)
            except Exception:
                pass

            # Wait for content to load
            page.wait_for_timeout(SCROLL_DELAY_MS)

            # Get post-scroll state
            try:
                post = page.evaluate(JS_SCROLL_INFO)
            except Exception as e:
                log.error(f"[scrape] Post-scroll info error: {e}")
                break

            # Extract ads
            try:
                raw_ads = page.evaluate(JS_EXTRACT_ADS)
                state["ads"] = raw_ads
            except Exception as e:
                log.error(f"[scrape] Ad extraction error: {e}")
                state["errors"].append(str(e))
                break

            current_count = len(state["ads"])
            log.info(
                f"[scrape] Scroll #{scroll_iteration}: {current_count} ads "
                f"(prev: {previous_ad_count}, stale: {stale_scroll_count}/{MAX_STALE_SCROLLS}) | "
                f"height: {pre['scrollHeight']}->{post['scrollHeight']}, "
                f"pos: {pre['scrollY']:.0f}->{post['scrollY']:.0f}"
            )

            # Check if we have enough
            if current_count >= limit:
                log.info(f"[scrape] Reached target: {current_count} >= {limit}")
                break

            # Stale scroll detection
            if current_count == previous_ad_count:
                stale_scroll_count += 1
                if stale_scroll_count == 1:
                    try:
                        stale_diag = page.evaluate(JS_COLLECT_DIAGNOSTICS)
                        stale_diag["label"] = "first-stale-scroll"
                        state["diagnostics"].append(stale_diag)
                        log.info(f"[scrape] First stale scroll diagnostics: "
                                  f"hasRateLimit={stale_diag['hasRateLimit']}, "
                                  f"hasSeeMoreButton={stale_diag['hasSeeMoreButton']}")
                    except Exception:
                        pass
                if stale_scroll_count >= MAX_STALE_SCROLLS:
                    log.info(f"[scrape] Stopping: {MAX_STALE_SCROLLS} stale scrolls at {current_count} ads")
                    break
            else:
                stale_scroll_count = 0

            previous_ad_count = current_count

        # --- Final diagnostics ---
        try:
            final_diag = page.evaluate(JS_COLLECT_DIAGNOSTICS)
            final_diag["label"] = "after-scrape-complete"
            state["diagnostics"].append(final_diag)
        except Exception:
            pass

        log.info(f"[scrape] page_action complete: {len(state['ads'])} ads in {(time.time() - action_start):.1f}s")

    # --- Execute with StealthyFetcher ---
    try:
        log.info("[scrape] Launching StealthyFetcher...")
        log.info("[scrape] Config: headless=True, network_idle=True, block_webrtc=True, hide_canvas=True, allow_webgl=True")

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

        log.info(f"[scrape] StealthyFetcher returned status: {response.status}")

        # Build result from state
        ads = state["ads"][:limit]
        collected_ads = [asdict(ScrapedAd(**ad)) for ad in ads]
        advertiser_name = state["advertiser_name"]
        diagnostics = state["diagnostics"]
        blocked_requests = state["blocked_requests"]
        console_errors = state["console_errors"]
        errors = state["errors"]

    except Exception as e:
        log.error(f"[scrape] StealthyFetcher failed: {e}", exc_info=True)
        errors.append(str(e))

    duration_ms = int((time.time() - start_time) * 1000)
    success = len(collected_ads) > 0 and len(errors) == 0

    log.info(f"[scrape] DONE: success={success}, ads={len(collected_ads)}, duration={duration_ms}ms, errors={errors}")
    if blocked_requests:
        log.warning(f"[scrape] Blocked requests: {blocked_requests}")

    return asdict(ScrapeResult(
        success=success,
        ads=collected_ads,
        totalFound=len(collected_ads),
        errors=errors,
        durationMs=duration_ms,
        advertiserName=advertiser_name,
        diagnostics=diagnostics,
        blockedRequests=blocked_requests,
        consoleErrors=console_errors,
    ))


# --- Diagnose ---

def diagnose(facebook_page_id: str) -> dict:
    start_time = time.time()
    url = build_url(facebook_page_id)

    log.info(f"[diagnose] Starting for {facebook_page_id}")
    log.info(f"[diagnose] URL: {url}")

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

        # Capture console
        def on_console(msg):
            state["console_messages"].append({"type": msg.type, "text": msg.text[:500]})

        def on_response(response):
            if response.status == 403:
                state["blocked_requests"].append(f"403: {response.url[:200]}")

        page.on("console", on_console)
        page.on("response", on_response)

        # Cookie consent
        log.info("[diagnose] Dismissing cookie consent...")
        try:
            page.evaluate(JS_DISMISS_COOKIE)
            page.wait_for_timeout(1000)
        except Exception:
            pass

        # Wait for settle
        page.wait_for_timeout(5000)

        # Page diagnostics
        log.info("[diagnose] Collecting page diagnostics...")
        try:
            state["page_diagnostics"] = page.evaluate(JS_COLLECT_DIAGNOSTICS)
            log.info(f"[diagnose] Page diag: {json.dumps(state['page_diagnostics'], indent=2)}")
        except Exception as e:
            log.error(f"[diagnose] Page diagnostics error: {e}")

        # JS state
        log.info("[diagnose] Checking JS state...")
        try:
            state["js_state"] = page.evaluate("""
                () => {
                    const scripts = Array.from(document.querySelectorAll('script[src]'));
                    return {
                        totalScripts: scripts.length,
                        scriptSrcs: scripts.slice(0, 20).map(s => (s.getAttribute('src') || '').substring(0, 100)),
                        hasFbJs: scripts.some(s => (s.getAttribute('src') || '').includes('rsrc.php')),
                        bodyClassCount: document.body.className.split(' ').length,
                        htmlLang: document.documentElement.lang,
                    };
                }
            """)
            log.info(f"[diagnose] JS state: {json.dumps(state['js_state'])}")
        except Exception as e:
            log.error(f"[diagnose] JS state error: {e}")

        # Scroll test
        log.info("[diagnose] Testing scroll...")
        try:
            pre_scroll_ads = page.evaluate(f"() => document.querySelectorAll('{AD_CONTAINER_SELECTOR}').length")
            pre_scroll_height = page.evaluate("() => document.body.scrollHeight")

            page.evaluate("() => window.scrollTo({ top: document.body.scrollHeight, behavior: 'smooth' })")
            page.wait_for_timeout(5000)

            post_scroll_ads = page.evaluate(f"() => document.querySelectorAll('{AD_CONTAINER_SELECTOR}').length")
            post_scroll_height = page.evaluate("() => document.body.scrollHeight")

            scroll_truly_loaded = (
                (post_scroll_ads > pre_scroll_ads) if pre_scroll_ads > 0
                else (post_scroll_ads > 25)
            )

            state["scroll_test"] = {
                "preScrollAds": pre_scroll_ads,
                "postScrollAds": post_scroll_ads,
                "preScrollHeight": pre_scroll_height,
                "postScrollHeight": post_scroll_height,
                "newAdsLoaded": post_scroll_ads - pre_scroll_ads,
                "heightGrew": post_scroll_height > pre_scroll_height,
                "verdict": "INFINITE_SCROLL_WORKING" if scroll_truly_loaded else "INFINITE_SCROLL_BROKEN",
            }
            log.info(f"[diagnose] Scroll test: {json.dumps(state['scroll_test'])}")
        except Exception as e:
            log.error(f"[diagnose] Scroll test error: {e}")
            state["scroll_test"] = {"error": str(e)}

        # Screenshot
        log.info("[diagnose] Taking screenshot...")
        try:
            buf = page.screenshot(type="jpeg", quality=70, full_page=False)
            import base64
            state["screenshot_b64"] = base64.b64encode(buf).decode("utf-8")
            log.info(f"[diagnose] Screenshot captured: {len(buf)} bytes")
        except Exception as e:
            log.error(f"[diagnose] Screenshot error: {e}")

    # Execute
    try:
        log.info("[diagnose] Launching StealthyFetcher...")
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
        log.info(f"[diagnose] StealthyFetcher returned status: {response.status}")
    except Exception as e:
        log.error(f"[diagnose] StealthyFetcher failed: {e}", exc_info=True)
        return {
            "error": str(e),
            "durationMs": int((time.time() - start_time) * 1000),
        }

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
