import logging
import sys
import os
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from typing import Optional

from scraper import scrape, diagnose

# --- Logging setup ---

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout,
)
log = logging.getLogger("server")

# --- FastAPI app ---

app = FastAPI(title="Scrapling Facebook Ad Library Scraper")


# --- Request models ---

class ScrapeRequest(BaseModel):
    facebookPageId: str
    adLimit: Optional[int] = 400


class DiagnoseRequest(BaseModel):
    facebookPageId: str


# --- Endpoints ---

@app.get("/health")
def health():
    return {
        "status": "ok",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "engine": "scrapling-stealthy",
        "python": sys.version,
    }


@app.post("/scrape")
def scrape_endpoint(req: ScrapeRequest):
    if not req.facebookPageId or not req.facebookPageId.strip():
        raise HTTPException(status_code=400, detail="facebookPageId is required")

    log.info(f"POST /scrape facebookPageId={req.facebookPageId} adLimit={req.adLimit}")

    try:
        result = scrape(req.facebookPageId, req.adLimit or 400)
        return result
    except Exception as e:
        log.error(f"Scrape failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/diagnose")
def diagnose_endpoint(req: DiagnoseRequest):
    if not req.facebookPageId or not req.facebookPageId.strip():
        raise HTTPException(status_code=400, detail="facebookPageId is required")

    log.info(f"POST /diagnose facebookPageId={req.facebookPageId}")

    try:
        result = diagnose(req.facebookPageId)
        return result
    except Exception as e:
        log.error(f"Diagnose failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 3003))
    log.info(f"Starting server on port {port}")
    uvicorn.run(app, host="0.0.0.0", port=port)
