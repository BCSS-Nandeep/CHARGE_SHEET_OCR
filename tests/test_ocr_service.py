"""OCR availability and error reporting (no OCR engine is run here)."""

import io
import os

import pytest
from PIL import Image

from app.services import ocr_service
from app.services.ocr_service import OcrService, ocr_result_from_remote_json


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (40, 20), "white").save(buf, format="PNG")
    return buf.getvalue()


def test_model_hoster_connectivity_probe_disabled():
    assert os.environ.get("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK") == "True"


def test_pytesseract_without_binary_is_not_an_engine(monkeypatch):
    monkeypatch.setattr(ocr_service.shutil, "which", lambda _: None)
    monkeypatch.setattr(ocr_service, "_WINDOWS_TESSERACT", ocr_service.Path("Z:/nonexistent/tesseract.exe"))
    assert ocr_service.tesseract_binary() is None
    assert ocr_service.tesseract_available() is False


def test_engine_failure_is_reported_not_returned_as_empty_text(monkeypatch):
    monkeypatch.setenv("OCR_ENABLED", "true")
    monkeypatch.delenv("OCR_REMOTE_URL", raising=False)
    from app.config import get_settings

    get_settings.cache_clear()

    class Broken:
        def predict(self, _):
            raise RuntimeError("kernel not supported")

    monkeypatch.setattr(ocr_service, "paddleocr_available", lambda: True)
    monkeypatch.setattr(OcrService, "_get_paddle", lambda self, lang="en": Broken())
    monkeypatch.setattr(ocr_service, "tesseract_binary", lambda: None)
    monkeypatch.setenv("OCR_LANG", "en")
    get_settings.cache_clear()
    res = OcrService().recognize_png(_png())
    assert res.lines == []
    assert res.error and "PaddleOCR failed" in res.error


def test_disabled_ocr_reports_reason(monkeypatch):
    monkeypatch.setenv("OCR_ENABLED", "false")
    monkeypatch.delenv("OCR_REMOTE_URL", raising=False)
    from app.config import get_settings

    get_settings.cache_clear()
    res = OcrService().recognize_png(_png())
    assert res.error and "disabled" in res.error.lower()
    assert OcrService().is_available() is False


def test_parse_paddle_v3_and_v2_shapes_keep_boxes():
    v3 = [{"rec_texts": ["DISTRICT", ""], "rec_scores": [0.99, 0.1], "rec_boxes": [[10, 20, 110, 50], [0, 0, 1, 1]]}]
    lines = OcrService._parse_paddle_result(v3)
    assert [(l.text, l.bbox) for l in lines] == [("DISTRICT", (10.0, 20.0, 110.0, 50.0))]
    v2 = [[[[[5, 5], [50, 5], [50, 25], [5, 25]], ("FIR No.", 0.95)]]]
    lines = OcrService._parse_paddle_result(v2)
    assert lines[0].text == "FIR No." and lines[0].bbox == (5.0, 5.0, 50.0, 25.0)


def test_ocr_result_from_remote_json_maps_contract():
    payload = {
        "engine": "paddleocr+en,hi,te",
        "langs_used": ["en", "hi", "te"],
        "likely_handwriting": False,
        "image_width": 100,
        "image_height": 50,
        "mean_confidence": 0.9,
        "lines": [
            {"text": "FIR No.", "confidence": 0.95, "bbox": [1, 2, 3, 4], "poly": [[1, 2], [3, 2], [3, 4], [1, 4]]},
            {"text": "  ", "confidence": 0.1, "bbox": [0, 0, 1, 1], "poly": None},
        ],
        "error": None,
    }
    res = ocr_result_from_remote_json(payload)
    assert res.engine.startswith("paddleocr")
    assert res.langs_used == ["en", "hi", "te"]
    assert res.image_width == 100 and res.image_height == 50
    assert len(res.lines) == 1
    assert res.lines[0].text == "FIR No." and res.lines[0].bbox == (1.0, 2.0, 3.0, 4.0)
    assert res.lines[0].poly == [(1.0, 2.0), (3.0, 2.0), (3.0, 4.0), (1.0, 4.0)]
    assert res.error is None


def test_remote_branch_posts_multipart(monkeypatch):
    monkeypatch.setenv("OCR_ENABLED", "true")
    monkeypatch.setenv("OCR_REMOTE_URL", "http://gpu.example:8780/")
    monkeypatch.setenv("OCR_SERVICE_TOKEN", "secret-token")
    monkeypatch.setenv("OCR_LANG", "en,hi")
    from app.config import get_settings

    get_settings.cache_clear()

    class FakeResp:
        status_code = 200

        def json(self):
            return {
                "engine": "paddleocr+en,hi",
                "langs_used": ["en", "hi"],
                "likely_handwriting": False,
                "image_width": 40,
                "image_height": 20,
                "mean_confidence": 0.8,
                "lines": [{"text": "HELLO", "confidence": 0.8, "bbox": [0, 0, 10, 10], "poly": None}],
                "error": None,
            }

    calls = {}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, headers=None, files=None, data=None):
            calls["url"] = url
            calls["headers"] = headers
            calls["files"] = files
            calls["data"] = data
            return FakeResp()

    import httpx

    monkeypatch.setattr(httpx, "Client", FakeClient)

    svc = OcrService()
    assert svc.uses_remote() is True
    assert svc.engine_name() == "remote"
    assert svc.is_available() is True
    res = svc.recognize_png(_png())
    assert calls["url"] == "http://gpu.example:8780/v1/ocr/recognize"
    assert calls["headers"]["Authorization"] == "Bearer secret-token"
    assert calls["files"]["file"][0] == "page.png"
    assert calls["data"]["lang"] == "en,hi"
    assert res.lines[0].text == "HELLO"
    assert res.engine == "paddleocr+en,hi"


def test_local_branch_when_remote_url_empty(monkeypatch):
    monkeypatch.setenv("OCR_ENABLED", "true")
    monkeypatch.delenv("OCR_REMOTE_URL", raising=False)
    monkeypatch.setenv("OCR_LANG", "en")
    from app.config import get_settings

    get_settings.cache_clear()
    monkeypatch.setattr(ocr_service, "paddleocr_available", lambda: False)
    monkeypatch.setattr(ocr_service, "tesseract_binary", lambda: None)
    svc = OcrService()
    assert svc.uses_remote() is False
    res = svc.recognize_png(_png())
    assert res.engine == "none"
    assert res.error and "No local OCR" in res.error


def test_remote_missing_token_reports_error(monkeypatch):
    monkeypatch.setenv("OCR_ENABLED", "true")
    monkeypatch.setenv("OCR_REMOTE_URL", "http://gpu.example:8780")
    monkeypatch.setenv("OCR_SERVICE_TOKEN", "")
    from app.config import get_settings

    get_settings.cache_clear()
    svc = OcrService()
    assert svc.is_available() is False
    res = svc.recognize_png(_png())
    assert res.error and "OCR_SERVICE_TOKEN" in res.error


@pytest.mark.ocr
@pytest.mark.skipif(os.environ.get("RUN_OCR_TESTS") != "1", reason="set RUN_OCR_TESTS=1 to run local OCR")
def test_real_ocr_on_scanned_fixture(monkeypatch, fixtures_dir):
    monkeypatch.setenv("OCR_ENABLED", "true")
    from app.config import get_settings
    from app.services.extraction_service import ExtractionService

    get_settings.cache_clear()
    data = ExtractionService(db=None).process(fixtures_dir / "sample_04_scanned_image.pdf")
    assert data.extraction_status.value == "complete"
    assert any("901/2021" in f.value for f in data.fields)
    assert data.page_summaries[0].text_source == "ocr"
