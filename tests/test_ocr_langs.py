"""Multi-lang OCR helpers (no Paddle required)."""

from types import SimpleNamespace

from app.services.ocr_langs import (
    bbox_iou,
    likely_handwriting,
    merge_ocr_lines,
    parse_ocr_langs,
    tess_lang_string,
)


def _line(text, conf, bbox):
    return SimpleNamespace(text=text, confidence=conf, bbox=bbox)


def test_parse_ocr_langs_aliases_and_dedupe():
    assert parse_ocr_langs("en,hi,te") == ["en", "hi", "te"]
    assert parse_ocr_langs("eng+hindi+telugu") == ["en", "hi", "te"]
    assert parse_ocr_langs("en, en, hi") == ["en", "hi"]
    assert parse_ocr_langs("") == ["en"]


def test_tess_lang_string():
    assert tess_lang_string(["en", "hi", "te"]) == "eng+hin+tel"


def test_merge_keeps_higher_confidence_on_overlap():
    a = [_line("DISTRICT", 0.6, (10, 10, 100, 30))]
    b = [_line("DISTRICT", 0.95, (12, 11, 98, 29))]
    merged = merge_ocr_lines([a, b])
    assert len(merged) == 1 and merged[0].confidence == 0.95


def test_merge_keeps_non_overlapping_lines():
    a = [_line("English", 0.9, (10, 10, 80, 30))]
    b = [_line("తెలుగు", 0.9, (10, 50, 80, 70))]
    merged = merge_ocr_lines([a, b])
    assert [m.text for m in merged] == ["English", "తెలుగు"]


def test_bbox_iou():
    assert bbox_iou((0, 0, 10, 10), (0, 0, 10, 10)) == 1.0
    assert bbox_iou((0, 0, 10, 10), (20, 20, 30, 30)) == 0.0


def test_likely_handwriting_flag():
    # high-confidence printed-looking lines
    printed = [_line(f"Field label {i}", 0.95, (10, i * 20, 200, i * 20 + 14)) for i in range(8)]
    assert likely_handwriting(printed) is False
    # many low-confidence short fragments with uneven heights
    hand = [
        _line("ab", 0.4, (10, i * 18, 40, i * 18 + (8 if i % 2 else 22)))
        for i in range(10)
    ]
    assert likely_handwriting(hand) is True
