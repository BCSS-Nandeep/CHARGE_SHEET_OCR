"""Format checks and cross-checks against the CCTNS values of the same crime. Standard library only.

These never change a value. They produce flags and a confidence level, so that only well-supported values are loaded
automatically and the rest go to a review queue.
"""

from __future__ import annotations

import difflib
import re
from datetime import date, datetime
from typing import Any, Dict, List, Optional

# --- placeholders seen in the live ir_db data (treated as "empty" everywhere) --------------------------------------
_EMPTY_TOKENS = {"", "-", "--", "---", "n/a", "na", "nil", "none", "null", "nan", "not available", "not known", ".", "0",
                 "000", "unknown"}
_SENTINEL_DATES = {date(1900, 1, 1), date(1970, 1, 1), date(1899, 12, 30)}


def is_empty(value: Any) -> bool:
    """True for None, blank text, 'nan', 'N/A', '-', a 1900-01-01 placeholder date and similar."""
    if value is None:
        return True
    if isinstance(value, (datetime, date)):
        d = value.date() if isinstance(value, datetime) else value
        return d in _SENTINEL_DATES
    if isinstance(value, (list, tuple, set, dict)):
        return len(value) == 0
    s = re.sub(r"\s+", " ", str(value)).strip().lower()
    return s in _EMPTY_TOKENS or bool(re.fullmatch(r"(1900-01-01|1899-12-30|1970-01-01|01[./-]01[./-]1900)([ t].*)?", s))


def looks_sci_notation(value: Any) -> bool:
    """An Excel-damaged number such as '9.99999E+011' stored instead of a mobile / Aadhaar number."""
    return bool(re.fullmatch(r"\s*\d(?:\.\d+)?[eE]\+\d+\s*", str(value or "")))


# --- identifiers ----------------------------------------------------------------------------------------------------
_D = ((0, 1, 2, 3, 4, 5, 6, 7, 8, 9), (1, 2, 3, 4, 0, 6, 7, 8, 9, 5), (2, 3, 4, 0, 1, 7, 8, 9, 5, 6),
      (3, 4, 0, 1, 2, 8, 9, 5, 6, 7), (4, 0, 1, 2, 3, 9, 5, 6, 7, 8), (5, 9, 8, 7, 6, 0, 4, 3, 2, 1),
      (6, 5, 9, 8, 7, 1, 0, 4, 3, 2), (7, 6, 5, 9, 8, 2, 1, 0, 4, 3), (8, 7, 6, 5, 9, 3, 2, 1, 0, 4),
      (9, 8, 7, 6, 5, 4, 3, 2, 1, 0))
_P = ((0, 1, 2, 3, 4, 5, 6, 7, 8, 9), (1, 5, 7, 6, 2, 8, 3, 0, 9, 4), (5, 8, 0, 3, 7, 9, 6, 1, 4, 2),
      (8, 9, 1, 6, 0, 4, 3, 5, 2, 7), (9, 4, 5, 3, 1, 2, 6, 8, 7, 0), (4, 2, 8, 6, 5, 7, 3, 9, 0, 1),
      (2, 7, 9, 3, 8, 0, 6, 4, 1, 5), (7, 0, 4, 6, 9, 1, 3, 2, 5, 8))


def aadhaar_valid(number: str) -> bool:
    """12 digits, not starting with 0/1, and the Verhoeff check digit is right."""
    digits = re.sub(r"\D", "", number or "")
    if len(digits) != 12 or digits[0] in "01":
        return False
    c = 0
    for i, ch in enumerate(reversed(digits)):
        c = _D[c][_P[i % 8][int(ch)]]
    return c == 0


def normalize_aadhaar(text: str) -> Optional[str]:
    """The first valid 12-digit Aadhaar number in the text (spaces / dashes removed), else None."""
    for m in re.finditer(r"(?<!\d)(\d{4})[\s-]?(\d{4})[\s-]?(\d{4})(?!\d)", text or ""):
        cand = "".join(m.groups())
        if aadhaar_valid(cand):
            return cand
    return None


def normalize_mobiles(text: str) -> List[str]:
    """Valid Indian mobile numbers (10 digits starting 6-9; +91 / 0 prefixes removed), in order, de-duplicated."""
    out: List[str] = []
    for m in re.finditer(r"(?<!\d)(?:\+?91[\s-]?|0)?([6-9]\d{4}[\s-]?\d{5})(?!\d)", text or ""):
        n = re.sub(r"\D", "", m.group(1))
        if len(n) == 10 and n not in out:
            out.append(n)
    return out


def normalize_pan(text: str) -> Optional[str]:
    m = re.search(r"\b([A-Z]{5}\d{4}[A-Z])\b", (text or "").upper().replace(" ", ""))
    return m.group(1) if m else None


_DATE_FORMATS = ("%d.%m.%Y", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%y", "%d/%m/%y", "%d-%m-%y", "%Y-%m-%d", "%d %b %Y",
                 "%d %B %Y", "%d-%b-%Y")


def parse_date(text: Any) -> Optional[date]:
    """A real calendar date between 1900 and today+1y, else None. Placeholder dates are rejected."""
    s = re.sub(r"[^\w./\- ]", "", str(text or "")).strip()
    m = re.search(r"\d{1,4}[./-]\d{1,2}[./-]\d{2,4}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}", s)
    if not m:
        return None
    for fmt in _DATE_FORMATS:
        try:
            d = datetime.strptime(m.group(0).strip(), fmt).date()
        except ValueError:
            continue
        if d in _SENTINEL_DATES or d.year < 1900 or d > date(date.today().year + 1, 12, 31):
            return None
        return d
    return None


# --- text comparison ------------------------------------------------------------------------------------------------
def norm_text(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def name_similarity(a: Any, b: Any) -> float:
    """0..1, tolerant of word order, initials ('S/o'), alias parts after '@', and spacing."""
    def tokens(x: Any) -> List[str]:
        full = str(x or "")
        parts = re.split(r"@|\balias\b", full, flags=re.I)
        # the split is meant to drop a nickname in "John alias Johnny", keeping the real name before it.
        # a leaked question-label ("2. Alias ...") leaves only noise before "alias" (no real name there),
        # so the real name after it would be thrown away; fall back to the whole string in that case.
        before = norm_text(parts[0])
        source = parts[0] if re.search(r"[a-z]{2,}", before) else full
        return sorted(t for t in norm_text(source).split() if t not in {"s", "o", "so", "sri", "smt", "mr", "mrs"})

    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return 0.0
    return difflib.SequenceMatcher(None, " ".join(ta), " ".join(tb)).ratio()


def fir_key(text: Any) -> Optional[str]:
    """'742/2025' from 'Cr.No 742/2025 U/s ...' (number/year, leading zeros removed), else None."""
    m = re.search(r"(?<!\d)(\d{1,5})\s*[/\-]\s*(20\d{2}|19\d{2}|\d{2})(?!\d)", str(text or ""))
    if not m:
        return None
    year = m.group(2)
    if len(year) == 2:
        year = "20" + year
    return f"{int(m.group(1))}/{year}"


_PS_NOISE = re.compile(r"\b(ps|p\s*s|police|station|ps\.|limits|rural|urban|town|city|pstn)\b", re.I)


def ps_key(text: Any) -> str:
    return re.sub(r"\s+", " ", _PS_NOISE.sub(" ", norm_text(text).replace(".", " "))).strip()


def ps_similarity(a: Any, b: Any) -> float:
    ka, kb = ps_key(a), ps_key(b)
    if not ka or not kb:
        return 0.0
    if ka == kb or ka in kb or kb in ka:
        return 1.0
    return difflib.SequenceMatcher(None, ka, kb).ratio()


# --- cross-check of an IR candidate against the CCTNS record of the same report ---------------------------------------
def cross_check_ir(candidate: Dict[str, Any], meta: Dict[str, Any]) -> Dict[str, Any]:
    """Compare what the report says with what CCTNS holds for the same crime/person.

    ``candidate`` is the IR-54 main record from ``irmap``; ``meta`` has cctns_fir_num, cctns_ps_name, cctns_district,
    cctns_person_name, cctns_relative_name (any may be missing). Returns per-check results and an overall confidence:
    ``high`` (FIR number AND police station agree and the name agrees), ``medium`` (FIR number and one of the others),
    ``low`` (everything else, including when nothing could be compared).
    """
    checks: Dict[str, Any] = {}
    flags: List[str] = []

    def put(name: str, status: str, detail: Any = None) -> None:
        checks[name] = {"status": status, **({"value": detail} if detail is not None else {})}

    ocr_fir = fir_key(candidate.get("Cr_No"))
    db_fir = fir_key(meta.get("cctns_fir_num"))
    if ocr_fir and db_fir:
        put("cr_no", "match" if ocr_fir == db_fir else "mismatch")
        if ocr_fir != db_fir:
            flags.append("cr_no_differs_from_cctns")
    else:
        put("cr_no", "not_compared")

    if candidate.get("Police_Station") and meta.get("cctns_ps_name"):
        sim = ps_similarity(candidate["Police_Station"], meta["cctns_ps_name"])
        put("police_station", "match" if sim >= 0.8 else "mismatch", round(sim, 2))
        if sim < 0.8:
            flags.append("police_station_differs_from_cctns")
    else:
        put("police_station", "not_compared")

    if candidate.get("Name_of_Accused") and meta.get("cctns_person_name"):
        sim = name_similarity(candidate["Name_of_Accused"], meta["cctns_person_name"])
        put("name", "match" if sim >= 0.8 else "mismatch", round(sim, 2))
        if sim < 0.8:
            flags.append("name_differs_from_cctns")
    else:
        put("name", "not_compared")

    if candidate.get("Father_Name") and meta.get("cctns_relative_name"):
        sim = name_similarity(candidate["Father_Name"], meta["cctns_relative_name"])
        put("father_name", "match" if sim >= 0.75 else "mismatch", round(sim, 2))
    else:
        put("father_name", "not_compared")

    ok = lambda k: checks[k]["status"] == "match"  # noqa: E731
    if checks["father_name"]["status"] == "mismatch":
        # a wrong-person match with a similar name usually also has a different father/relative name; a confirmed
        # mismatch here outweighs everything else matching, so it is never "high" or "medium"
        confidence = "low"
        flags.append("father_name_differs_from_cctns")
    elif ok("cr_no") and ok("police_station") and ok("name") and ok("father_name"):
        confidence = "high"
    elif ok("cr_no") and (ok("police_station") or ok("name")):
        confidence = "medium"
    elif ok("name") and ok("police_station"):
        confidence = "medium"
    else:
        confidence = "low"
    return {"checks": checks, "flags": flags, "confidence": confidence}


def text_contains_values(text: str, values: Dict[str, Any]) -> Dict[str, Any]:
    """Charge sheets: do the numbers CCTNS holds for this chargesheet appear in the OCR text? (a sanity measure)"""
    flat = re.sub(r"\s+", "", (text or "").lower())
    out: Dict[str, Any] = {}
    for key, val in values.items():
        if is_empty(val):
            continue
        needle = re.sub(r"\s+", "", str(val).lower())
        if key in ("fir_num", "chargesheet_no", "court_case_num"):
            k = fir_key(val)
            hit = (k is not None and re.sub(r"\s+", "", k) in flat) or needle in flat
            if not hit and k:  # '742/2025' may be printed '742 / 2025' or '742-2025'
                n, y = k.split("/")
                hit = bool(re.search(rf"(?<!\d){n}\s*[/\-]\s*{y}(?!\d)", text or ""))
        else:
            hit = needle in flat
        out[key] = bool(hit)
    return out
