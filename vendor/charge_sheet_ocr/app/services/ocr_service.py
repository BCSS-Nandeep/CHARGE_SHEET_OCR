"""Local OCR — PaddleOCR preferred, optional local Tesseract fallback.

Never transmits images externally. Engines are only reported as available
when they can actually run on this host (a pip-installed ``pytesseract``
wrapper without the tesseract binary is *not* an OCR engine).
"""

from __future__ import annotations

import importlib.util
import io
import os
import shutil
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

from app.config import get_settings
from app.logging_utils import get_logger, safe_exc_message

logger = get_logger(__name__)

# PaddleX probes HuggingFace / ModelScope / AIStudio / BOS connectivity when it
# builds its model hoster list. Models must be prefetched; never probe.
os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")

_ocr_lock = threading.Lock()
_ocr_by_lang: dict = {}  # paddle lang code -> PaddleOCR instance
_paddle_init_errors: dict = {}  # lang -> error string (per-lang; one bad lang must not kill the others)

_WINDOWS_TESSERACT = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")


@dataclass
class OcrLine:
    text: str
    confidence: float
    bbox: Tuple[float, float, float, float]  # x0, y0, x1, y1 in image pixels
    poly: Optional[List[Tuple[float, float]]] = None  # rotated quad (tl, tr, br, bl) when available


@dataclass
class OcrResult:
    engine: str
    lines: List[OcrLine] = field(default_factory=list)
    image_width: int = 0
    image_height: int = 0
    error: Optional[str] = None
    langs_used: List[str] = field(default_factory=list)
    likely_handwriting: bool = False

    @property
    def text(self) -> str:
        return "\n".join(line.text for line in self.lines)

    @property
    def mean_confidence(self) -> float:
        if not self.lines:
            return 0.0
        return sum(line.confidence for line in self.lines) / len(self.lines)


def ocr_result_from_remote_json(payload: dict) -> OcrResult:
    """Map gpu_ocr ``/v1/ocr/recognize`` JSON onto ``OcrResult``."""
    lines: List[OcrLine] = []
    for item in payload.get("lines") or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        bbox_raw = item.get("bbox") or [0, 0, 0, 0]
        try:
            bbox = tuple(float(v) for v in bbox_raw[:4])  # type: ignore[misc]
            if len(bbox) != 4:
                bbox = (0.0, 0.0, 0.0, 0.0)
        except (TypeError, ValueError):
            bbox = (0.0, 0.0, 0.0, 0.0)
        poly = None
        poly_raw = item.get("poly")
        if isinstance(poly_raw, list) and len(poly_raw) == 4:
            try:
                poly = [(float(p[0]), float(p[1])) for p in poly_raw]
            except (TypeError, ValueError, IndexError):
                poly = None
        try:
            conf = float(item.get("confidence") or 0.0)
        except (TypeError, ValueError):
            conf = 0.0
        lines.append(OcrLine(text=text, confidence=conf, bbox=bbox, poly=poly))  # type: ignore[arg-type]
    langs = payload.get("langs_used") or []
    if not isinstance(langs, list):
        langs = []
    return OcrResult(
        engine=str(payload.get("engine") or "remote"),
        lines=lines,
        image_width=int(payload.get("image_width") or 0),
        image_height=int(payload.get("image_height") or 0),
        error=(str(payload["error"]) if payload.get("error") else None),
        langs_used=[str(x) for x in langs],
        likely_handwriting=bool(payload.get("likely_handwriting")),
    )


def paddleocr_available() -> bool:
    """Importable without importing (importing paddle takes seconds)."""
    return (
        importlib.util.find_spec("paddleocr") is not None
        and importlib.util.find_spec("paddle") is not None
    )


def tesseract_binary() -> Optional[str]:
    configured = (get_settings().tesseract_cmd or "").strip()
    if configured:
        return configured if Path(configured).is_file() else None
    found = shutil.which("tesseract")
    if found:
        return found
    if _WINDOWS_TESSERACT.is_file():
        return str(_WINDOWS_TESSERACT)
    return None


def tesseract_available() -> bool:
    return tesseract_binary() is not None and importlib.util.find_spec("pytesseract") is not None


class OcrService:
    """OCR facade: remote gpu_ocr when OCR_REMOTE_URL is set, else local Paddle/Tesseract."""

    def __init__(self) -> None:
        self.settings = get_settings()

    def remote_url(self) -> str:
        return (self.settings.ocr_remote_url or "").strip().rstrip("/")

    def uses_remote(self) -> bool:
        return bool(self.remote_url())

    def is_available(self) -> bool:
        if not self.settings.ocr_enabled:
            return False
        if self.uses_remote():
            return bool((self.settings.ocr_service_token or "").strip())
        return paddleocr_available() or tesseract_available()

    def engine_name(self) -> str:
        if not self.settings.ocr_enabled:
            return "disabled"
        if self.uses_remote():
            return "remote"
        if paddleocr_available():
            return "paddleocr"
        if tesseract_available():
            return "tesseract"
        return "none"

    def status(self) -> dict:
        from app.services.ocr_langs import parse_ocr_langs

        base = {
            "enabled": self.settings.ocr_enabled,
            "engine": self.engine_name(),
            "mode": "remote" if self.uses_remote() else "local",
            "ocr_langs": parse_ocr_langs(self.settings.ocr_lang),
            "paddleocr_installed": paddleocr_available(),
            "paddleocr_errors": dict(_paddle_init_errors),
            "tesseract_binary": bool(tesseract_binary()),
            "remote_url": self.remote_url() or None,
            "remote_health": None,
            "paddleocr_error": None,
        }
        if self.uses_remote():
            base["remote_health"] = self.ping_remote()
            rh = base["remote_health"] or {}
            if rh.get("ok") is False:
                base["paddleocr_error"] = rh.get("error") or "remote OCR unreachable"
            elif not (self.settings.ocr_service_token or "").strip():
                base["paddleocr_error"] = "OCR_SERVICE_TOKEN empty while OCR_REMOTE_URL is set"
        elif _paddle_init_errors:
            base["paddleocr_error"] = "; ".join(_paddle_init_errors.values())
        return base

    def ping_remote(self) -> dict:
        """GET {OCR_REMOTE_URL}/health. Returns {ok, ...} without raising."""
        url = self.remote_url()
        if not url:
            return {"ok": False, "error": "OCR_REMOTE_URL empty"}
        try:
            import httpx

            timeout = float(self.settings.ocr_remote_timeout_seconds or 120)
            with httpx.Client(timeout=min(timeout, 15.0)) as client:
                r = client.get(f"{url}/health")
            if r.status_code != 200:
                return {"ok": False, "error": f"HTTP {r.status_code}", "body": r.text[:200]}
            data = r.json()
            data["ok"] = True
            return data
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": safe_exc_message(exc)}

    def _recognize_remote(self, png_bytes: bytes) -> OcrResult:
        import httpx

        url = self.remote_url()
        token = (self.settings.ocr_service_token or "").strip()
        if not token:
            return OcrResult(engine="remote", error="OCR_SERVICE_TOKEN empty while OCR_REMOTE_URL is set")
        timeout = float(self.settings.ocr_remote_timeout_seconds or 120)
        try:
            with httpx.Client(timeout=timeout) as client:
                r = client.post(
                    f"{url}/v1/ocr/recognize",
                    headers={"Authorization": f"Bearer {token}"},
                    files={"file": ("page.png", png_bytes, "image/png")},
                    data={"lang": self.settings.ocr_lang} if self.settings.ocr_lang else None,
                )
            if r.status_code != 200:
                return OcrResult(
                    engine="remote",
                    error=f"remote OCR HTTP {r.status_code}: {r.text[:300]}",
                )
            return ocr_result_from_remote_json(r.json())
        except Exception as exc:  # noqa: BLE001
            msg = f"remote OCR failed: {safe_exc_message(exc)}"
            logger.warning(msg)
            return OcrResult(engine="remote", error=msg)

    def _get_paddle(self, lang: str):
        """One PaddleOCR instance per language code (``en`` / ``hi`` / ``te``)."""
        if not paddleocr_available() or lang in _paddle_init_errors:
            return None
        with _ocr_lock:
            if lang in _ocr_by_lang:
                return _ocr_by_lang[lang]
            try:
                from paddleocr import PaddleOCR

                try:
                    # PaddleOCR 3.x
                    tuning = {}
                    if self.settings.ocr_det_limit_side_len > 0:
                        tuning = {
                            "text_det_limit_type": "max",
                            "text_det_limit_side_len": self.settings.ocr_det_limit_side_len,
                        }
                    if self.settings.ocr_det_box_thresh > 0:
                        tuning["text_det_box_thresh"] = self.settings.ocr_det_box_thresh
                    orient = bool(self.settings.ocr_use_orientation)
                    inst = PaddleOCR(
                        lang=lang,
                        use_textline_orientation=orient,
                        use_doc_orientation_classify=orient,
                        use_doc_unwarping=False,
                        enable_mkldnn=self.settings.ocr_enable_mkldnn,
                        cpu_threads=self.settings.ocr_cpu_threads,
                        **tuning,
                    )
                except TypeError:
                    # PaddleOCR 2.x constructor
                    inst = PaddleOCR(
                        use_angle_cls=True,
                        lang=lang,
                        show_log=False,
                        enable_mkldnn=self.settings.ocr_enable_mkldnn,
                    )
                _ocr_by_lang[lang] = inst
                logger.info("PaddleOCR initialized locally lang=%s", lang)
                return inst
            except Exception as exc:
                _paddle_init_errors[lang] = (
                    f"PaddleOCR init failed for lang={lang} ({safe_exc_message(exc)}). Models must be "
                    "cached locally; downloads are blocked in offline mode."
                )
                logger.warning(_paddle_init_errors[lang])
                return None

    @staticmethod
    def _parse_paddle_result(result) -> List[OcrLine]:
        """Normalize PaddleOCR 2.x / 3.x result shapes into OcrLines."""
        lines: List[OcrLine] = []
        if not result:
            return lines
        for page in result:
            if page is None:
                continue
            data = None
            if isinstance(page, dict):
                data = page
            elif hasattr(page, "keys") and hasattr(page, "__getitem__"):
                try:
                    data = {k: page[k] for k in page.keys()}
                except Exception:
                    data = None
            if data is not None and ("rec_texts" in data or "texts" in data):
                texts = data.get("rec_texts") or data.get("texts") or []
                scores = data.get("rec_scores") if data.get("rec_scores") is not None else []
                polys = data.get("rec_polys")
                boxes = data.get("rec_boxes")
                if boxes is None:
                    boxes = polys
                for i, txt in enumerate(texts):
                    if not txt or not str(txt).strip():
                        continue
                    conf = float(scores[i]) if i < len(scores) else 0.0
                    bbox = _to_bbox(boxes[i]) if boxes is not None and i < len(boxes) else (0.0, 0.0, 0.0, 0.0)
                    poly = _to_poly(polys[i]) if polys is not None and i < len(polys) else None
                    lines.append(OcrLine(str(txt).strip(), conf, bbox, poly))
                continue
            # 2.x: [[[box], (text, conf)], ...]
            if not isinstance(page, (list, tuple)):
                continue
            for item in page:
                if not item or not isinstance(item, (list, tuple)) or len(item) < 2:
                    continue
                text_info = item[1]
                if isinstance(text_info, (list, tuple)) and len(text_info) >= 2:
                    txt, conf = text_info[0], float(text_info[1])
                else:
                    txt, conf = str(text_info), 0.0
                if txt and str(txt).strip():
                    lines.append(OcrLine(str(txt).strip(), conf, _to_bbox(item[0]), _to_poly(item[0])))
        return lines

    def recognize_png(self, png_bytes: bytes) -> OcrResult:
        """OCR a PNG image in-memory. Errors are reported, never swallowed as 'no text'.

        When ``OCR_REMOTE_URL`` is set, posts the PNG to gpu_ocr and maps the JSON back.
        Otherwise runs local Paddle (multi-lang merge) / Tesseract.
        """
        from app.services.ocr_langs import likely_handwriting, merge_ocr_lines, parse_ocr_langs, tess_lang_string

        if not self.settings.ocr_enabled:
            return OcrResult(engine="disabled", error="OCR disabled (OCR_ENABLED=false)")

        if self.uses_remote():
            return self._recognize_remote(png_bytes)

        from PIL import Image

        img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
        width, height = img.size
        errors: List[str] = []
        langs = parse_ocr_langs(self.settings.ocr_lang)

        if paddleocr_available():
            try:
                import numpy as np

                arr = np.array(img)
                groups: List[List[OcrLine]] = []
                used: List[str] = []
                for lang in langs:
                    paddle = self._get_paddle(lang)
                    if paddle is None:
                        if lang in _paddle_init_errors:
                            errors.append(_paddle_init_errors[lang])
                        continue
                    with _ocr_lock:
                        if hasattr(paddle, "predict"):
                            result = paddle.predict(arr)
                        else:
                            result = paddle.ocr(arr, cls=True)
                    groups.append(self._parse_paddle_result(result))
                    used.append(lang)
                if groups:
                    lines = merge_ocr_lines(groups) if len(groups) > 1 else list(groups[0])
                    return OcrResult(
                        engine="paddleocr" + (f"+{','.join(used)}" if len(used) > 1 else ""),
                        lines=lines,
                        image_width=width,
                        image_height=height,
                        langs_used=used,
                        likely_handwriting=likely_handwriting(lines),
                    )
            except Exception as exc:
                msg = f"PaddleOCR failed: {safe_exc_message(exc)}"
                logger.warning(msg)
                errors.append(msg)

        binary = tesseract_binary()
        if binary and importlib.util.find_spec("pytesseract") is not None:
            try:
                lines = _tesseract_lines(img, binary, tess_lang_string(langs))
                return OcrResult(
                    engine="tesseract",
                    lines=lines,
                    image_width=width,
                    image_height=height,
                    langs_used=list(langs),
                    likely_handwriting=likely_handwriting(lines),
                )
            except Exception as exc:
                msg = f"Tesseract failed: {safe_exc_message(exc)}"
                logger.warning(msg)
                errors.append(msg)

        if not errors:
            errors.append("No local OCR engine installed (PaddleOCR or Tesseract)")
        return OcrResult(engine="none", image_width=width, image_height=height, error="; ".join(errors))


def _to_bbox(box) -> Tuple[float, float, float, float]:
    """Accept [x0,y0,x1,y1] or a 4-point polygon [[x,y], ...]."""
    try:
        items = box.tolist() if hasattr(box, "tolist") else list(box)
        flat: List[float] = []
        for item in items:
            if isinstance(item, (list, tuple)):
                flat.extend(float(v) for v in item)
            else:
                flat.append(float(item))
    except Exception:
        return (0.0, 0.0, 0.0, 0.0)
    if len(flat) == 4:
        x0, y0, x1, y1 = flat
        return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
    xs, ys = flat[0::2], flat[1::2]
    if not xs or not ys:
        return (0.0, 0.0, 0.0, 0.0)
    return (min(xs), min(ys), max(xs), max(ys))


def _to_poly(points) -> Optional[List[Tuple[float, float]]]:
    """4-point polygon [[x,y]*4] → list of tuples; None for axis-aligned [x0,y0,x1,y1]."""
    try:
        items = points.tolist() if hasattr(points, "tolist") else list(points)
        if len(items) == 4 and all(isinstance(p, (list, tuple)) and len(p) == 2 for p in items):
            return [(float(x), float(y)) for x, y in items]
    except Exception:
        pass
    return None


def _tesseract_lines(img, binary: str, lang: str) -> List[OcrLine]:
    import pytesseract

    pytesseract.pytesseract.tesseract_cmd = binary
    # ``lang`` may already be ``eng+hin+tel`` from tess_lang_string(); map single codes too
    tess_lang = lang if "+" in lang else {"en": "eng", "hi": "hin", "te": "tel"}.get(lang, lang)
    data = pytesseract.image_to_data(img, lang=tess_lang, output_type=pytesseract.Output.DICT)
    grouped: dict = {}
    for i, word in enumerate(data.get("text", [])):
        if not word or not word.strip():
            continue
        key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
        x, y, w, h = data["left"][i], data["top"][i], data["width"][i], data["height"][i]
        conf = float(data["conf"][i]) / 100.0 if float(data["conf"][i]) >= 0 else 0.0
        grouped.setdefault(key, []).append((word.strip(), conf, (x, y, x + w, y + h)))
    lines: List[OcrLine] = []
    for words in grouped.values():
        text = " ".join(w for w, _, _ in words)
        conf = sum(c for _, c, _ in words) / len(words)
        x0 = min(b[0] for _, _, b in words)
        y0 = min(b[1] for _, _, b in words)
        x1 = max(b[2] for _, _, b in words)
        y1 = max(b[3] for _, _, b in words)
        lines.append(OcrLine(text, conf, (float(x0), float(y0), float(x1), float(y1))))
    lines.sort(key=lambda line: (line.bbox[1], line.bbox[0]))
    return lines
