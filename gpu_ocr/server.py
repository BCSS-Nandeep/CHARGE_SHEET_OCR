"""FastAPI OCR microservice for dopams-gpu.

Run from repo root:
  uvicorn gpu_ocr.server:app --host 0.0.0.0 --port 8780

Auth: Authorization: Bearer <OCR_SERVICE_TOKEN> (required for /v1/*; /health is open).
"""

from __future__ import annotations

import logging
import os
import secrets
from functools import lru_cache
from typing import Optional

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from gpu_ocr.engine import EngineSettings, GpuOcrEngine

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("gpu_ocr.server")

app = FastAPI(title="DOPAMS GPU OCR", version="1.0.0", description="PaddleOCR en/hi/te microservice")
_bearer = HTTPBearer(auto_error=False)


@lru_cache
def _token() -> str:
    return (os.environ.get("OCR_SERVICE_TOKEN") or "").strip()


@lru_cache
def _engine() -> GpuOcrEngine:
    return GpuOcrEngine(
        EngineSettings(
            ocr_lang=os.environ.get("OCR_LANG", "en,hi,te"),
            ocr_enable_mkldnn=os.environ.get("OCR_ENABLE_MKLDNN", "false").lower() in ("1", "true", "yes"),
            ocr_cpu_threads=int(os.environ.get("OCR_CPU_THREADS", "8")),
            ocr_det_limit_side_len=int(os.environ.get("OCR_DET_LIMIT_SIDE_LEN", "1600")),
            ocr_det_box_thresh=float(os.environ.get("OCR_DET_BOX_THRESH", "0.3")),
            ocr_use_orientation=os.environ.get("OCR_USE_ORIENTATION", "false").lower() in ("1", "true", "yes"),
            tesseract_cmd=os.environ.get("TESSERACT_CMD", ""),
        )
    )


def require_token(creds: Optional[HTTPAuthorizationCredentials] = Depends(_bearer)) -> None:
    expected = _token()
    if not expected:
        raise HTTPException(status_code=503, detail="OCR_SERVICE_TOKEN is not configured on the server")
    got = (creds.credentials if creds else "") or ""
    if not secrets.compare_digest(got, expected):
        raise HTTPException(status_code=401, detail="invalid or missing bearer token")


@app.get("/health")
def health():
    st = _engine().status()
    return {
        "status": "ok" if st.get("paddle_ok") or st.get("tesseract") else "degraded",
        "engine": st.get("engine"),
        "langs": st.get("langs"),
        "paddle_ok": st.get("paddle_ok"),
        "paddleocr_installed": st.get("paddleocr_installed"),
        "paddleocr_errors": st.get("paddleocr_errors"),
    }


@app.post("/v1/ocr/recognize", dependencies=[Depends(require_token)])
async def recognize(
    file: UploadFile = File(..., description="PNG (or other PIL-readable) page image"),
    lang: Optional[str] = Form(None, description="Override OCR_LANG, e.g. en,hi,te"),
):
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="empty file")
    if len(data) > 40 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="file too large (max 40 MiB)")
    result = _engine().recognize_png(data, lang=lang)
    return result.to_api_dict()


def main() -> None:
    import uvicorn

    host = os.environ.get("OCR_SERVICE_HOST", "0.0.0.0")
    port = int(os.environ.get("OCR_SERVICE_PORT", "8780"))
    if not _token():
        logger.error("OCR_SERVICE_TOKEN must be set before starting")
        raise SystemExit(2)
    logger.info("starting gpu_ocr on %s:%s langs=%s", host, port, os.environ.get("OCR_LANG", "en,hi,te"))
    uvicorn.run("gpu_ocr.server:app", host=host, port=port, workers=1, log_level="info")


if __name__ == "__main__":
    main()
