"""Key fields of a charge sheet (district, police station, Cr.No, dates, charge sheet no, sections). Standard library only.

Taken from the labelled fields the OCR service found; when a layout prints them in one line instead (old CCTNS v1 cover
pages: "Dist: X, P.S: Y, Year: 2021, FIR No.172/21, Dtd: 26-10-2021") they are read from the page text. ``sources`` records
which way each value was found. Nothing is guessed: a key that is not printed is simply absent.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

_DATE = r"\d{1,2}\s*[./-]\s*\d{1,2}\s*[./-]\s*\d{2,4}"
# next-field labels that OCR layouts sometimes glue into the previous value cell
_FIELD_BLEED = re.compile(
    r"(?i)\b(?:year|fir\s*\.?\s*no|cr\.?\s*no|crime\s*no|act\s*/?\s*&?\s*sections?|charge\s*sheet|"
    r"final\s*report|district|dated|police\s*station|type\s*of\s*final)\b"
)
# short keys: reject values longer than a real printed answer (sections intentionally omitted — they can be long)
_MAX_LEN = {
    "district": 45,
    "police_station": 45,
    "cr_no": 15,
    "year": 4,
    "fir_date": 14,
    "chargesheet_no": 15,
    "chargesheet_date": 14,
}


def _norm_label(s: Any) -> str:
    return re.sub(r"[^a-z]", "", str(s or "").lower())


def _field(fields: List[Dict[str, Any]], *names: str) -> Optional[str]:
    want = [_norm_label(n) for n in names]
    for f in fields:
        if f.get("label") and _norm_label(f["label"]) in want and str(f.get("value") or "").strip():
            return " ".join(str(f["value"]).split())
    for f in fields:
        if f.get("label") and any(_norm_label(f["label"]).startswith(w) for w in want) and str(f.get("value") or "").strip():
            return " ".join(str(f["value"]).split())
    return None


def _as_date(v: Optional[str]) -> Optional[str]:
    """Keep only a real calendar date. Rejects broken placeholders ("-= Error =-") and paragraph bleed where the
    labelled cell absorbed the next form rows but still contains a date somewhere. If the value *starts* with a
    date and the rest is clearly the next form fields, the leading date alone is salvaged."""
    if not v:
        return None
    v = re.sub(r"\s+", " ", v).strip()
    m = re.fullmatch(rf"({_DATE})\.?", v)
    if m:
        return m.group(1)
    m = re.match(rf"^({_DATE})\b", v)
    if not m:
        return None
    rest = v[m.end():].strip(" ,.;:-")
    if not rest:
        return m.group(1)
    # salvage leading date only when the tail is obvious form continuation, not arbitrary prose
    if _FIELD_BLEED.search(rest) or re.match(r"\d+\.\s", rest):
        return m.group(1)
    return None


def _date_field(fields: List[Dict[str, Any]], *names: str) -> Optional[str]:
    """Like ``_field``, but for a date-labelled field: some source forms carry a broken template placeholder
    ("-= Error =-") printed right where the date should be -- it is genuinely on the page, not an OCR error, so
    ``_field`` returns it as-is. Only a value that actually looks like a date is accepted; anything else is treated
    as not found, so the text-scan fallback below gets a chance instead of a placeholder being stored as a date."""
    return _as_date(_field(fields, *names))


def _short_field(fields: List[Dict[str, Any]], name: str, *labels: str) -> Optional[str]:
    """Like ``_field``, but rejects values that are clearly the next form rows glued into this cell (overlong,
    multi-sentence, or containing the next field's label). Those are treated as not found so a text-scan
    fallback can still recover a short answer when one is printed elsewhere."""
    v = _field(fields, *labels)
    if not v:
        return None
    v = re.sub(r"\s+", " ", v).strip()
    if len(v) > _MAX_LEN[name]:
        return None
    if name in ("district", "police_station") and len(v.split()) > 6:
        return None  # real PS/district names are short; longer runs are almost always glued prose
    if _FIELD_BLEED.search(v):
        return None
    if re.search(r"[.!?]\s+[A-Z]", v):  # "Jagtial town. He is the Police…" / mid-cell sentence break
        return None
    if name == "year" and not re.fullmatch(r"\d{4}", v):
        return None
    if name == "chargesheet_no" and not re.match(r"\d", v):  # reject bleed like "/2022" with no sheet number
        return None
    if name == "cr_no" and not re.search(r"\d", v):
        return None
    return v


def _clean(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    v = re.sub(r"\s+", " ", v).strip(" ,.;:-")
    return v or None


def extract_keys(fields: List[Dict[str, Any]], text: str) -> Dict[str, Any]:
    flat = re.sub(r"\s+", " ", text or "")
    keys: Dict[str, Optional[str]] = {
        "district": _short_field(fields, "district", "District"),
        "police_station": _short_field(fields, "police_station", "Police Station", "P.S.", "PS"),
        "cr_no": _short_field(fields, "cr_no", "Cr. No.", "Cr No", "Crime No", "FIR No", "Cr.No"),
        "year": _short_field(fields, "year", "Year"),
        "fir_date": _as_date(_field(fields, "Dated", "FIR Date", "Date of FIR")),
        "chargesheet_no": _short_field(fields, "chargesheet_no", "Charge sheet No.", "Chargesheet No", "Final Report No"),
        "chargesheet_date": _date_field(fields, "Date", "Charge sheet Date", "Chargesheet Date"),
        "sections": _field(fields, "Act/Sections", "Acts and Sections", "Act & Sections", "Sections"),
    }
    sources = {k: "field" for k, v in keys.items() if v}

    def fill(name: str, value: Optional[str]) -> None:
        value = _clean(value)
        if value and not keys.get(name):
            keys[name] = value
            sources[name] = "text"

    # one-line cover: "Dist: Medak, P.S: Manoharabad, Year: 2021, FIR No.172/21, Dtd: 26-10-2021"
    # separators vary between forms: "P.S:" / "PS." / "P.S,", "FIR No." / "FIR.No.", "Dtd" / "Dated" / "Date";
    # the FIR number may carry its year ("74/2020", "172/21") or be printed alone ("121"), then the printed Year applies
    m = re.search(
        r"Dist\s*[:.]?\s*(?P<d>[A-Za-z][A-Za-z .()'-]{2,40}?)\s*[,.]?\s*P\s*\.?\s*S\s*[:.,]?\s*(?P<ps>[A-Za-z][A-Za-z .()'-]{2,40}?)\s*[,.]?"
        r"\s*Year\s*[:.]?\s*(?P<y>\d{4})\s*,?\s*(?:FIR|Cr)\s*\.?\s*No\.?\s*[:.]?\s*(?P<n>\d{1,5})(?:\s*/\s*(?P<yy>\d{2,4}))?"
        rf"(?:\s*,?\s*(?:Dtd|Dated|Date)\s*[:.]?\s*(?P<dt>{_DATE}))?", flat, re.I)
    if m:
        fill("district", m["d"])
        fill("police_station", m["ps"])
        fill("year", m["y"])
        fill("cr_no", f"{m['n']}/{m['yy'] or m['y']}")
        fill("fir_date", m["dt"])
    if not keys["cr_no"]:
        m = re.search(r"(?:Cr\.?\s*No|Crime\s*No|FIR\s*No)\.?\s*[:.]?\s*(\d{1,5})\s*/\s*(\d{2,4})", flat, re.I)
        if m:
            fill("cr_no", f"{m[1]}/{m[2]}")
    if not keys["police_station"]:
        m = re.search(r"P\.?\s*S\.?\s*[:.]\s*([A-Za-z][A-Za-z .()'-]{2,40}?)(?=\s*[,;]|\s{2,}|\s+(?:Year|FIR|Cr|Dist)\b|$)", flat)
        if m:
            fill("police_station", m[1])
    if not keys["chargesheet_date"]:
        m = re.search(rf"Charge\s*Sheet\s*Date\s*[:.]?\s*({_DATE})", flat, re.I)
        if m:
            fill("chargesheet_date", m[1])
    if not keys["chargesheet_no"]:
        m = re.search(r"Charge\s*Sheet\s*No\.?\s*[:.]?\s*(\d{1,5}\s*/\s*\d{4})", flat, re.I)
        if m:
            fill("chargesheet_no", m[1])
    if not keys["sections"]:
        m = re.search(r"Act\s*&?\s*Sections?\s*[:.]?\s*(U\s*/\s*s\.?\s*[^.]{3,80}?(?:Act|NDPS|IPC|BNS)[A-Za-z0-9 .&()/-]{0,30})", flat, re.I)
        if m:
            fill("sections", m[1])

    # year printed as 2 digits ("172/21") is completed from the printed Year, or read as 20yy
    cr = keys.get("cr_no")
    if cr:
        n = re.search(r"(\d{1,5})\s*/\s*(\d{2,4})", cr)
        if n:
            yy = n[2] if len(n[2]) == 4 else "20" + n[2]
            keys["cr_no"] = f"{int(n[1])}/{yy}"
        elif keys.get("year") and re.fullmatch(r"\d{1,5}", cr.strip()):
            keys["cr_no"] = f"{int(cr)}/{keys['year']}"
    return {"keys": {k: v for k, v in keys.items() if v}, "sources": sources}
