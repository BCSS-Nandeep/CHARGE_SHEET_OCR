#!/usr/bin/env python3
"""Smoke app OcrService remote facade (run on etl from repo root)."""
from __future__ import annotations

from pathlib import Path

from app.config import get_settings
from app.services.ocr_service import OcrService


def main() -> int:
    get_settings.cache_clear()
    svc = OcrService()
    print("status", svc.status())
    png = Path("/tmp/ocr_smoke.png").read_bytes()
    res = svc.recognize_png(png)
    print("engine", res.engine, "lines", [ln.text for ln in res.lines], "error", res.error)
    return 0 if res.lines and not res.error else 1


if __name__ == "__main__":
    raise SystemExit(main())
