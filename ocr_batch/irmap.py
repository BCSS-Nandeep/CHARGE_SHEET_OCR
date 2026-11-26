"""Map the standard-template IR (32 sections) onto the IR-54 tables. Standard library only.

Rules that keep this safe:
* A column is filled only from a field that holds a value in the report. Nothing is inferred or invented.
* Values are copied as written, except identifiers that are validated and normalised (Aadhaar, mobile, PAN, dates).
  An identifier that fails validation is NOT written to its column; it is kept under ``rejected`` for the reviewer.
* Template content that has no IR-54 column stays in ``extra`` (and in the full ``standard_ir`` JSON), so nothing is lost.
* ``provenance`` says which template field each column came from.

Input: the ``standard_ir`` dict (``{"sections": {"s01_individual_particulars": {...}, ...}}``) produced by
``app.ir_standard`` (rule reader or VLM). Output: see ``to_ir54``.
"""

from __future__ import annotations

import difflib
import re
from typing import Any, Dict, List, Optional, Tuple

from ocr_batch import validate as V

# IR-54 main columns that the template can supply (ir_db.ir_54_data + the 5 columns the form expects)
MAIN_COLUMNS = (
    "IR_of_Accused", "District_Commissionerate", "Police_Station", "Cr_No", "Section_of_Law", "Name_of_Accused",
    "Father_Name", "DOB_Age", "Present_Address", "Native_Address", "Native_State", "Mobile_No", "PAN_No", "Aadhar_No",
    "Ration_Card_No", "Vehicle_RC_No", "occupation", "identification_marks", "DL_No", "Bank_Acount_Details",
    "Nationality", "Accused_Status_Arrested_Absconding", "Facts_of_the_Case",
    "Date_of_Report", "Investigation_officer", "Passport_No",
)


# ---- access helpers ------------------------------------------------------------------------------------------------
def _sec(std: Dict[str, Any], key: str) -> Dict[str, Any]:
    return (std.get("sections") or {}).get(key) or {}


def _text(v: Any) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, dict):  # choice field
        sel = v.get("selected")
        parts = list(sel) if isinstance(sel, (list, tuple)) else ([sel] if sel else [])
        if v.get("other"):
            parts.append(v["other"])
        v = ", ".join(str(p) for p in parts if p)
    s = re.sub(r"[ \t]+", " ", str(v)).strip()
    return None if V.is_empty(s) else s


def _rows(sec: Dict[str, Any], table: str) -> List[Dict[str, Any]]:
    return [r for r in (sec.get(table) or []) if isinstance(r, dict)]


def _row_text(r: Dict[str, Any], key: str) -> Optional[str]:
    return _text(r.get(key))


def _row_has_data(r: Dict[str, Any]) -> bool:
    return any(_text(v) for v in r.values())


# ---- the mapper ------------------------------------------------------------------------------------------------------
def to_ir54(std: Dict[str, Any], meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Return {"main": {...}, "provenance": {...}, "rejected": {...}, "children": {...}, "extra": {...}}."""
    meta = meta or {}
    main: Dict[str, Any] = {}
    prov: Dict[str, str] = {}
    rejected: Dict[str, Any] = {}
    notes: List[str] = []

    def put(col: str, value: Optional[str], source: str) -> None:
        if value is not None and not V.is_empty(value):
            main[col] = value
            prov[col] = source

    s00, s01, s02 = _sec(std, "s00_narrative"), _sec(std, "s01_individual_particulars"), _sec(std, "s02_unique_identifiers")
    s03, s04, s16 = _sec(std, "s03_physical_features"), _sec(std, "s04_socio_economic_profile"), _sec(std, "s16_arrest_particulars")
    s24, s28, s29 = _sec(std, "s24_present_whereabouts"), _sec(std, "s28_source_of_procurement"), _sec(std, "s29_financial_history")

    # -- identity (s01) --
    name, trimmed = clean_name(join_name(_text(s01.get("name_first")), _text(s01.get("name_middle")),
                                         _text(s01.get("name_last"))))
    if trimmed:
        notes.append("name_trimmed_at_" + trimmed)
    alias = _text(s01.get("alias"))
    if alias and {t.lower() for t in alias.split()} <= {t.lower() for t in name.replace("@", " ").split()}:
        alias = None  # an alias that only repeats part of the name adds nothing
    if name:
        put("Name_of_Accused", f"{name} @ {alias}" if alias else name, "s01.name_first/middle/last+alias")
        put("IR_of_Accused", name, "s01.name_first/middle/last")
    put("Father_Name", _text(s01.get("father_name")), "s01.father_name")
    put("DOB_Age", _text(s01.get("age")), "s01.age")
    put("Nationality", normalize_nationality(_text(s01.get("nationality"))), "s01.nationality")
    put("Present_Address", _text(s01.get("present_address")), "s01.present_address")
    perm = _text(s01.get("permanent_address"))
    if perm and _is_ditto(perm):
        rejected["Native_Address"] = f"{perm} (ditto: the report refers back to the present address)"
    else:
        put("Native_Address", perm, "s01.permanent_address")

    # -- identifiers (s02), validated --
    mobiles = V.normalize_mobiles(_text(s02.get("mobile_number")) or "")
    if mobiles:
        put("Mobile_No", ", ".join(mobiles), "s02.mobile_number")
    elif _text(s02.get("mobile_number")):
        rejected["Mobile_No"] = _text(s02.get("mobile_number"))
    aad_raw = _text(s02.get("aadhaar_number"))
    if aad_raw:
        aad = V.normalize_aadhaar(aad_raw)
        if aad:
            put("Aadhar_No", aad, "s02.aadhaar_number")
        else:
            rejected["Aadhar_No"] = aad_raw  # wrong length / failed check digit: not written
    pan_raw = _text(s02.get("pan_card"))
    if pan_raw:
        pan = V.normalize_pan(pan_raw)
        if pan:
            put("PAN_No", pan, "s02.pan_card")
        else:
            rejected["PAN_No"] = pan_raw
    put("Ration_Card_No", _text(s02.get("ration_card")), "s02.ration_card")
    put("Vehicle_RC_No", _text(s02.get("vehicles")), "s02.vehicles")
    put("DL_No", _text(s02.get("driving_license")), "s02.driving_license")
    put("Passport_No", _text(s02.get("passport")), "s02.passport")

    # -- physical / socio --
    put("identification_marks", _text(s03.get("identification_marks")), "s03.identification_marks")
    put("occupation", _text(s04.get("occupation")), "s04.occupation")

    # -- arrest particulars (s16) --
    put("Police_Station", _text(s16.get("police_station")), "s16.police_station")
    put("District_Commissionerate", _text(s16.get("district_unit")), "s16.district_unit")
    crsec = _text(s16.get("crime_no_section"))
    if crsec:
        key = V.fir_key(crsec)
        if key:
            put("Cr_No", key, "s16.crime_no_section")
        sections = split_sections_text(crsec)
        if sections:
            put("Section_of_Law", sections, "s16.crime_no_section")

    # -- status (s24): vocabulary of the live column is Arrested / Absconding / Notice --
    status = _text(s24.get("status"))
    if status:
        if re.search(r"abscond", status, re.I):
            put("Accused_Status_Arrested_Absconding", "Absconding", "s24.status")
        elif re.search(r"jail|bail|trial|arrest", status, re.I):
            put("Accused_Status_Arrested_Absconding", "Arrested", "s24.status")

    # -- money (direct copies only) --
    # Mode_of_Drug_Delivery is deliberately NOT mapped from s28: on 38 checked reports it agreed with the person-entered
    # value in 0 of 4 cases (the report says "Through bag", the form says "By Hand"); the s28 rows stay in ``extra``.
    bank = [b for b in (_row_text(r, "bank_details") for r in _rows(s29, "financial")) if b]
    put("Bank_Acount_Details", "; ".join(bank) or None, "s29.financial[].bank_details")

    # -- narrative (s00) --
    put("Facts_of_the_Case", _text(s00.get("part1_facts")) or _text(s00.get("part3_facts")), "s00.part1_facts|part3_facts")
    rd = V.parse_date(_text(s00.get("report_date")))
    if rd:
        put("Date_of_Report", rd.isoformat(), "s00.report_date")
    officer = _text(s00.get("officer"))
    station = _text(s00.get("officer_station"))
    put("Investigation_officer", f"{officer}, {station}" if officer and station else officer, "s00.officer")

    # What the report itself says, before CCTNS values are applied (used for the cross-check and for accuracy tests)
    ocr_values = dict(main)

    # -- key columns come from CCTNS when it has them: it is the register the case is identified by. The report's
    #    "Police Station" on the arrest form is often the ARRESTING station, not the one that registered the case. --
    for col, key in (("Cr_No", "cctns_fir_num"), ("Police_Station", "cctns_ps_name"), ("District_Commissionerate", "cctns_district")):
        if not V.is_empty(meta.get(key)):
            main[col] = str(meta[key]).strip()
            prov[col] = f"cctns:{key}"

    # -- child tables --
    children: Dict[str, List[Dict[str, Any]]] = {}
    prev = []
    for r in _rows(_sec(std, "s17_previous_cases"), "cases"):
        if not _row_has_data(r):
            continue
        prev.append({
            "Previous_Cr_No": _row_text(r, "cr_no"),
            "Previous_Section_of_Law": _row_text(r, "section_of_law"),
            "previous_police_station": _row_text(r, "ps"),
            "Previous_District_Commissionerate": _row_text(r, "dist_unit_division"),
        })
    if prev:
        children["previous_cases"] = prev

    social = _text(s02.get("social_media_account"))
    if social:
        accs = [a.strip() for a in re.split(r"[\n;,]+", social) if a.strip() and not V.is_empty(a)]
        children["social_media"] = [{"Social_Media_Accounts": a[:250], "Social_Media_Links": None} for a in accs]

    drugs = []
    for r in _rows(_sec(std, "s25_types_of_drugs_sold"), "drugs"):
        if _row_has_data(r):
            drugs.append({k: _row_text(r, k) for k in ("type_of_drug", "quantity", "earnings", "supplier", "supplies_to",
                                                       "mode_of_transport")})
    if drugs:
        children["drug_details"] = drugs

    sims = []
    for r in _rows(_sec(std, "s30_sim_details"), "sims"):
        if _row_has_data(r):
            sims.append({k: _row_text(r, k) for k in ("phone_no", "sdr", "imei", "accused_details", "true_caller_name")})
    if sims:
        children["sim_details"] = sims

    # sections without an IR-54 column are kept whole for the raw record
    covered = {"s00_narrative", "s01_individual_particulars", "s02_unique_identifiers", "s16_arrest_particulars",
               "s17_previous_cases", "s24_present_whereabouts", "s25_types_of_drugs_sold", "s28_source_of_procurement",
               "s29_financial_history", "s30_sim_details", "s03_physical_features", "s04_socio_economic_profile"}
    extra = {k: v for k, v in (std.get("sections") or {}).items() if k not in covered and _section_has_data(v)}

    return {"main": main, "ocr_values": ocr_values, "provenance": prov, "rejected": rejected, "children": children,
            "extra": extra, "notes": notes}


def join_name(first: Optional[str], middle: Optional[str], last: Optional[str]) -> str:
    """First + middle + last, without repeats: reports often type the whole name in 'first' and again in 'last'."""
    toks: List[str] = []
    for t in (first or "").split():
        if not toks or toks[-1].lower() != t.lower():  # "Ravi Ravi Kumar" -> "Ravi Kumar"
            toks.append(t)
    for part in (middle, last):
        for t in (part or "").split():
            if t.lower() not in {x.lower() for x in toks}:
                toks.append(t)
    return " ".join(toks)


_NAME_STOP = re.compile(r"(?i)^(r/o|s/o|d/o|w/o|c/o|occ\.?|occ:|occupation|age|aged|work|working|resident|resident\s*of|h\.?no\.?)$")


def clean_name(name: str) -> Tuple[str, Optional[str]]:
    """Cut text a report typed after the name in the same cell ('... R/o H.No 6-3-613', '... occ: ...').
    Returns (name, the marker it was cut at or None). A name is never cut to nothing."""
    toks = name.split()
    for i, t in enumerate(toks):
        if i >= 1 and (_NAME_STOP.match(t) or re.search(r"\d", t)):
            return " ".join(toks[:i]), re.sub(r"\W+", "", t.lower())[:8] or "marker"
    return name, None


def normalize_nationality(text: Optional[str]) -> Optional[str]:
    """'India', 'Indian ', 'Indain' -> 'Indian' (the live column's own spelling); any other nationality is kept as written."""
    if not text:
        return text
    k = re.sub(r"[^a-z]", "", text.lower())
    if k in ("india", "indian", "indians", "indiannational") or difflib.get_close_matches(k, ["indian"], n=1, cutoff=0.8):
        return "Indian"
    return text


_DITTO = re.compile(r"^[\s\-–_.]*(do|ditto|same|same as above|as above|dito)[\s\-–_.]*$", re.I)


def _is_ditto(text: str) -> bool:
    return bool(_DITTO.match(text))


_SECTIONISH = re.compile(r"(?i)ndps|ipc|bns|bnss|act\b|r\s*/\s*w|\d+\s*\(\s*[a-z0-9]+\s*\)")


def split_sections_text(crime_no_section: str) -> Optional[str]:
    """The law sections written in the 'Crime No. & Sec of law' cell, with the crime number and labels removed."""
    rest = re.sub(r"(?<!\d)\d{1,5}\s*[/\-]\s*(?:20|19)\d{2}(?!\d)", " ", crime_no_section, count=1)
    rest = re.sub(r"(?i)\b(cr\.?\s*no\.?|crime\s*no\.?|u\s*/\s*s\.?|under\s+sec(?:tion)?s?\.?|sec(?:tion)?s?\.?|of\s+law)\b\s*[:\-.]?",
                  " ", rest)
    rest = re.sub(r"\s+", " ", rest).strip(" ,.;:-&")
    if re.search(r"\d", rest) and _SECTIONISH.search(rest):
        return rest
    return None


def _section_has_data(sec: Any) -> bool:
    if isinstance(sec, dict):
        if "selected" in sec or "other" in sec:
            return bool(sec.get("selected") or sec.get("other"))
        return any(_section_has_data(v) for v in sec.values())
    if isinstance(sec, list):
        return any(_section_has_data(v) for v in sec)
    return bool(sec) and not V.is_empty(sec)


def fields_filled(mapped: Dict[str, Any]) -> Tuple[int, int]:
    """(number of IR-54 main columns filled from the report itself, number the template can supply)."""
    return len(mapped["ocr_values"]), len(MAIN_COLUMNS)
