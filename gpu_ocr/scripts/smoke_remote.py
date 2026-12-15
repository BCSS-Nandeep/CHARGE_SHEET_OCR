#!/usr/bin/env python3
"""Smoke: PNG -> gpu_ocr /v1/ocr/recognize (stdlib urllib; needs Pillow)."""
from __future__ import annotations

import io
import json
import os
import sys
import urllib.error
import urllib.request

from PIL import Image, ImageDraw


def main() -> int:
    url = (os.environ.get("OCR_REMOTE_URL") or "http://192.168.103.10:8780").rstrip("/")
    token = (os.environ.get("OCR_SERVICE_TOKEN") or "").strip()
    if not token:
        print("OCR_SERVICE_TOKEN required", file=sys.stderr)
        return 2

    img = Image.new("RGB", (400, 80), "white")
    ImageDraw.Draw(img).text((10, 25), "FIR No. 901/2021 District", fill="black")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    png = buf.getvalue()

    boundary = "----ocrboundary7f3a"
    parts = []
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"lang\"\r\n\r\nen\r\n".encode())
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"page.png\"\r\n"
        f"Content-Type: image/png\r\n\r\n".encode()
    )
    parts.append(png)
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    body = b"".join(parts)

    req = urllib.request.Request(f"{url}/v1/ocr/recognize", data=body, method="POST")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = resp.read().decode()
            status = resp.status
    except urllib.error.HTTPError as exc:
        print("status", exc.code)
        print(exc.read().decode()[:800])
        return 1

    print("status", status)
    data = json.loads(raw)
    print("engine", data.get("engine"), "lines", len(data.get("lines") or []), "err", data.get("error"))
    for ln in (data.get("lines") or [])[:8]:
        print(" ", round(float(ln.get("confidence") or 0), 3), ln.get("text"))
    return 0 if status == 200 and not data.get("error") else 1


if __name__ == "__main__":
    raise SystemExit(main())
