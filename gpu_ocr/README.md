# GPU OCR microservice (`gpu_ocr`)

Standalone FastAPI service that runs PaddleOCR (`en` / `hi` / `te`) on **dopams-gpu**.
IR/CS workers on **dopams-etl** call it over LAN when `OCR_REMOTE_URL` is set.

## API

| Method | Path | Auth | Notes |
|--------|------|------|--------|
| `GET` | `/health` | none | `{status, engine, langs, paddle_ok}` |
| `POST` | `/v1/ocr/recognize` | `Authorization: Bearer <OCR_SERVICE_TOKEN>` | multipart `file` (PNG) + optional `lang` |

Response matches app `OcrResult` (engine, langs_used, likely_handwriting, lines[], error).

## Run on dopams-gpu

```bash
cd ~/CHARGE_SHEET_OCR
git pull
bash gpu_ocr/scripts/bootstrap_gpu.sh   # creates .venv, .env token, links /data/venv-ocr site-packages
# user systemd (no root):
mkdir -p ~/.config/systemd/user
cp gpu_ocr/systemd/gpu-ocr.user.service ~/.config/systemd/user/gpu-ocr.service
systemctl --user daemon-reload
systemctl --user enable --now gpu-ocr
curl -sS http://127.0.0.1:8780/health
# keep running after logout (needs once, if allowed):
# sudo loginctl enable-linger tgeagle
```

System unit (root): `gpu_ocr/systemd/gpu-ocr.service` → `/etc/systemd/system/`.

Env file: `gpu_ocr/.env` (`OCR_SERVICE_TOKEN`, `OCR_LANG=en,hi,te`, port **8780**).

## Configure dopams-etl

In repo `.env` and/or `.env.batch` (and `vendor/charge_sheet_ocr/.env` for CS):

```
OCR_REMOTE_URL=http://192.168.103.10:8780
OCR_SERVICE_TOKEN=<same as gpu_ocr/.env>
OCR_REMOTE_TIMEOUT_SECONDS=120
```

Empty `OCR_REMOTE_URL` → local Paddle/Tesseract fallback.

Smoke from etl (with `/tmp/ocr_smoke.png` present):

```bash
bash gpu_ocr/scripts/smoke_curl.sh
```
