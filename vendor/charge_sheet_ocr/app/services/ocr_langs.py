"""OCR language list parsing, multi-engine line merge, and a handwriting heuristic.

Used by ``OcrService`` so English / Hindi / Telugu can run as separate Paddle (or Tesseract)
passes and be merged without inventing text. Pure functions — no engine imports.
"""

from __future__ import annotations

import re
import statistics
from typing import Any, Iterable, List, Sequence, Tuple

BBox = Tuple[float, float, float, float]

_LANG_ALIAS = {
    "eng": "en",
    "english": "en",
    "hin": "hi",
    "hindi": "hi",
    "devanagari": "hi",
    "tel": "te",
    "telugu": "te",
}

# Tesseract traineddata names
TESS_LANG = {"en": "eng", "hi": "hin", "te": "tel"}


def parse_ocr_langs(spec: str) -> List[str]:
    """``'en,hi,te'`` / ``'en+hi'`` → unique Paddle lang codes, default ``['en']``."""
    raw = (spec or "en").replace("+", ",").replace(";", ",")
    out: List[str] = []
    for part in raw.split(","):
        p = _LANG_ALIAS.get(part.strip().lower(), part.strip().lower())
        if p and p not in out:
            out.append(p)
    return out or ["en"]


def tess_lang_string(langs: Sequence[str]) -> str:
    """Tesseract multi-lang string, e.g. ``eng+hin+tel``."""
    parts = [TESS_LANG.get(l, l) for l in langs]
    return "+".join(dict.fromkeys(parts))  # unique, stable order


def bbox_iou(a: BBox, b: BBox) -> float:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    ix0, iy0 = max(ax0, bx0), max(ay0, by0)
    ix1, iy1 = min(ax1, bx1), min(ay1, by1)
    iw, ih = max(0.0, ix1 - ix0), max(0.0, iy1 - iy0)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    area_a = max(0.0, ax1 - ax0) * max(0.0, ay1 - ay0)
    area_b = max(0.0, bx1 - bx0) * max(0.0, by1 - by0)
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


def _norm_text(s: str) -> str:
    return re.sub(r"\s+", "", (s or "")).lower()


def merge_ocr_lines(groups: Iterable[Sequence[Any]], iou_thresh: float = 0.45) -> List[Any]:
    """Union lines from several language passes; overlapping boxes keep the higher-confidence text.

    Each line must have ``.text``, ``.confidence``, ``.bbox`` (x0,y0,x1,y1).
    """
    pooled: List[Any] = []
    for g in groups:
        pooled.extend(g)
    pooled.sort(key=lambda line: (line.bbox[1], line.bbox[0], -line.confidence))
    kept: List[Any] = []
    for line in pooled:
        if not str(line.text).strip():
            continue
        rival_i = None
        for i, other in enumerate(kept):
            same = _norm_text(line.text) and _norm_text(line.text) == _norm_text(other.text)
            close_y = abs((line.bbox[1] + line.bbox[3]) / 2 - (other.bbox[1] + other.bbox[3]) / 2) <= 12
            if bbox_iou(line.bbox, other.bbox) >= iou_thresh or (same and close_y):
                rival_i = i
                break
        if rival_i is None:
            kept.append(line)
        elif line.confidence > kept[rival_i].confidence:
            kept[rival_i] = line
    kept.sort(key=lambda line: (line.bbox[1], line.bbox[0]))
    return kept


def likely_handwriting(lines: Sequence[Any]) -> bool:
    """Heuristic: low / uneven OCR confidence and irregular line geometry — typical of handwriting on scans.

    Not a classifier. Used only to flag pages for human review, not to change the extracted text.
    """
    if len(lines) < 5:
        return False
    mean = sum(l.confidence for l in lines) / len(lines)
    low_ratio = sum(1 for l in lines if l.confidence < 0.55) / len(lines)
    heights = [max(1.0, l.bbox[3] - l.bbox[1]) for l in lines]
    mean_h = sum(heights) / len(heights)
    cv = (statistics.pstdev(heights) / mean_h) if mean_h > 0 and len(heights) > 1 else 0.0
    avg_len = sum(len(str(l.text)) for l in lines) / len(lines)
    if mean < 0.70 and low_ratio >= 0.40:
        return True
    if mean < 0.78 and low_ratio >= 0.30 and cv > 0.45 and avg_len < 12:
        return True
    return False
