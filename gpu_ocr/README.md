# GPU OCR service

Standalone PaddleOCR HTTP service (English / Hindi / Telugu). Deploy on **dopams-gpu**; call from **dopams-etl**.

## API

| Method | Path | Auth | Body |
|---|---|---|---|
| GET | `/health` | none | — |
| POST | `/v1/ocr/recognize` | `Authorization: Bearer <OCR_SERVICE_TOKEN>` | multipart `file` (PNG), optional `lang` |

Response matches app `OcrResult` JSON (`engine`, `langs_used`, `likely_handwriting`, `lines[]`, …).

OpenAPI: `http://<host>:8780/docs` when the service is up.

## Run locally (gpu)

```bash
cd ~/CHARGE_SHEET_OCR
python3 -m venv gpu_ocr/.venv
source gpu_ocr/.venv/bin/activate
pip install -r gpu_ocr/requirements.txt
# install paddlepaddle-gpu + paddleocr matching /data/venv-ocr
cp gpu_ocr/.env.example gpu_ocr/.env   # set OCR_SERVICE_TOKEN
set -a; source gpu_ocr/.env; set +a
python -m gpu_ocr.server
```

## systemd

```bash
sudo cp gpu_ocr/systemd/gpu-ocr.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now gpu-ocr
curl -sS http://127.0.0.1:8780/health
```

## Client (etl)

```env
OCR_REMOTE_URL=http://192.168.103.10:8780
OCR_SERVICE_TOKEN=<same as gpu>
OCR_REMOTE_TIMEOUT_SECONDS=120
```
