"""Standalone PaddleOCR engine for the GPU OCR HTTP service (en/hi/te multi-pass)."""

from __future__ import annotations

import importlib.util
import io
import logging
import os
import shutil
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from gpu_ocr.langs import likely_handwriting, merge_ocr_lines, parse_ocr_langs, tess_lang_string

os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")

logger = logging.getLogger("gpu_ocr.engine")

_ocr_lock = threading.Lock()
_ocr_by_lang: dict = {}
_paddle_init_errors: dict = {}
_WINDOWS_TESSERACT = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")


@dataclass
class EngineSettings:
    ocr_lang: str = "en,hi,te"
    ocr_enable_mkldnn: bool = False
    ocr_cpu_threads: int = 8
    ocr_det_limit_side_len: int = 1600
    ocr_det_box_thresh: float = 0.3
    ocr_use_orientation: bool = False
    tesseract_cmd: str = ""


@dataclass
class OcrLine:
    text: str
    confidence: float
    bbox: Tuple[float, float, float, float]
    poly: Optional[List[Tuple[float, float]]] = None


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
    def mean_confidence(self) -> float:
        if not self.lines:
            return 0.0
        return sum(line.confidence for line in self.lines) / len(self.lines)

    def to_api_dict(self) -> Dict[str, Any]:
        return {
            "engine": self.engine,
            "langs_used": list(self.langs_used),
            "likely_handwriting": self.likely_handwriting,
            "image_width": self.image_width,
            "image_height": self.image_height,
            "mean_confidence": round(self.mean_confidence, 4),
            "lines": [
                {
                    "text": line.text,
                    "confidence": line.confidence,
                    "bbox": list(line.bbox),
                    "poly": [list(p) for p in line.poly] if line.poly else None,
                }
                for line in self.lines
            ],
            "error": self.error,
        }


def paddleocr_available() -> bool:
    return (
        importlib.util.find_spec("paddleocr") is not None
        and importlib.util.find_spec("paddle") is not None
    )


def tesseract_binary(settings: EngineSettings) -> Optional[str]:
    configured = (settings.tesseract_cmd or "").strip()
    if configured:
        return configured if Path(configured).is_file() else None
    found = shutil.which("tesseract")
    if found:
        return found
    if _WINDOWS_TESSERACT.is_file():
        return str(_WINDOWS_TESSERACT)
    return None


def _safe_exc(exc: BaseException) -> str:
    return " ".join(str(exc).split())[:200]


class GpuOcrEngine:
    """Paddle multi-lang OCR with Tesseract fallback — no app.config dependency."""

    def __init__(self, settings: Optional[EngineSettings] = None) -> None:
        self.settings = settings or EngineSettings()

    def is_available(self) -> bool:
        return paddleocr_available() or bool(tesseract_binary(self.settings) and importlib.util.find_spec("pytesseract"))

    def status(self) -> dict:
        langs = parse_ocr_langs(self.settings.ocr_lang)
        return {
            "paddle_ok": paddleocr_available() and any(l not in _paddle_init_errors or l in _ocr_by_lang for l in langs),
            "paddleocr_installed": paddleocr_available(),
            "paddleocr_errors": dict(_paddle_init_errors),
            "langs": langs,
            "tesseract": bool(tesseract_binary(self.settings)),
            "engine": "paddleocr" if paddleocr_available() else ("tesseract" if tesseract_binary(self.settings) else "none"),
        }

    def _get_paddle(self, lang: str):
        if not paddleocr_available() or lang in _paddle_init_errors:
            return None
        with _ocr_lock:
            if lang in _ocr_by_lang:
                return _ocr_by_lang[lang]
            try:
                from paddleocr import PaddleOCR

                try:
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
                    inst = PaddleOCR(
                        use_angle_cls=True,
                        lang=lang,
                        show_log=False,
                        enable_mkldnn=self.settings.ocr_enable_mkldnn,
                    )
                _ocr_by_lang[lang] = inst
                logger.info("PaddleOCR initialized lang=%s", lang)
                return inst
            except Exception as exc:
                _paddle_init_errors[lang] = (
                    f"PaddleOCR init failed for lang={lang} ({_safe_exc(exc)}). Models must be cached locally."
                )
                logger.warning(_paddle_init_errors[lang])
                return None

    @staticmethod
    def _parse_paddle_result(result) -> List[OcrLine]:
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

    def recognize_png(self, png_bytes: bytes, lang: Optional[str] = None) -> OcrResult:
        from PIL import Image

        img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
        width, height = img.size
        errors: List[str] = []
        langs = parse_ocr_langs(lang or self.settings.ocr_lang)

        if paddleocr_available():
            try:
                import numpy as np

                arr = np.array(img)
                groups: List[List[OcrLine]] = []
                used: List[str] = []
                for code in langs:
                    paddle = self._get_paddle(code)
                    if paddle is None:
                        if code in _paddle_init_errors:
                            errors.append(_paddle_init_errors[code])
                        continue
                    with _ocr_lock:
                        if hasattr(paddle, "predict"):
                            result = paddle.predict(arr)
                        else:
                            result = paddle.ocr(arr, cls=True)
                    groups.append(self._parse_paddle_result(result))
                    used.append(code)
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
                msg = f"PaddleOCR failed: {_safe_exc(exc)}"
                logger.warning(msg)
                errors.append(msg)

        binary = tesseract_binary(self.settings)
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
                msg = f"Tesseract failed: {_safe_exc(exc)}"
                logger.warning(msg)
                errors.append(msg)

        if not errors:
            errors.append("No local OCR engine installed (PaddleOCR or Tesseract)")
        return OcrResult(engine="none", image_width=width, image_height=height, error="; ".join(errors))


def _to_bbox(box) -> Tuple[float, float, float, float]:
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
