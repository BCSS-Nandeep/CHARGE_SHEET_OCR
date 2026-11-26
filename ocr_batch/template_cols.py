"""The one place that says where every field of the IR template lives in the IR-54 tables.

Used by the schema generator, the dry-run planner and the loader, so they cannot disagree. Imports ``app.ir_standard.schema``
(the template itself); run it with the IR interpreter from the repository root.

* Template fields that an IR-54 column already holds (name, father, age, mobile, Aadhaar, ...) are mapped by ``irmap.to_ir54``
  and are listed in COVERED here so no duplicate column is created.
* Every other single-value field becomes a new nullable column on ``ir_db.ir_54_data`` named ``<Section>_<Field>``.
* Every table-shaped section becomes a child table ``ir_db."Ir_54_<Name>"`` with the same 7 header columns the existing
  child tables (passport, visa, previous cases ...) use, so rows are tied to their IR by the same natural key.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from app.ir_standard.schema import MULTI, SECTIONS, SINGLE, FieldSpec

# the natural key the existing IR-54 child tables carry (they have no foreign keys)
HEADER_KEY = ("IR_of_Accused", "District_Commissionerate", "Police_Station", "Cr_No", "Section_of_Law", "Name_of_Accused", "Father_Name")
AUDIT_COLUMNS = ("created_by", "created_at", "updated_by", "updated_at")

SECTION_SHORT = {
    "s00_narrative": "Narrative", "s01_individual_particulars": "Person", "s02_unique_identifiers": "Id",
    "s03_physical_features": "Physical", "s04_socio_economic_profile": "Socio", "s05_family_history": "Family",
    "s07_period_of_offence": "Offence_Period", "s09_regular_habits": "Habits", "s10_indulgence_before_offence": "Indulgence",
    "s14_share_of_amount_spent": "Share_Spent", "s16_arrest_particulars": "Arrest", "s24_present_whereabouts": "Whereabouts",
    "s27_peddling_period": "Peddling", "s32_dopams_links": "DOPAMS_Links",
}

# template fields already held by an existing IR-54 column (filled by irmap.to_ir54) -> no new column
COVERED: Dict[str, set] = {
    "s00_narrative": {"report_date", "officer", "officer_station", "part1_facts"},
    "s01_individual_particulars": {"name_first", "name_middle", "name_last", "alias", "father_name", "age", "nationality",
                                   "present_address", "permanent_address"},
    "s02_unique_identifiers": {"mobile_number", "aadhaar_number", "ration_card", "pan_card", "vehicles", "driving_license",
                               "passport", "social_media_account"},  # passport / social media live in their own child tables
    "s03_physical_features": {"identification_marks"},
    "s04_socio_economic_profile": {"occupation"},
    "s16_arrest_particulars": {"crime_no_section", "police_station", "district_unit"},
}

# table-shaped sections -> child table in ir_db (Ir_54_PreviousCases already exists and only gains columns)
CHILD_TABLES: Dict[Tuple[str, str], str] = {
    ("s05_family_history", "members"): "Ir_54_FamilyMembers",
    ("s06_associates", "associates"): "Ir_54_Associates",
    ("s08_local_contacts", "contacts"): "Ir_54_LocalContacts",
    ("s11_modus_operandi", "mo"): "Ir_54_ModusOperandi",
    ("s12_shelter", "shelter"): "Ir_54_Shelter",
    ("s13_disposal_of_property", "disposal"): "Ir_54_DisposalOfProperty",
    ("s15_cases_confessed", "cases"): "Ir_54_CasesConfessed",
    ("s17_previous_cases", "cases"): "Ir_54_PreviousCases",
    ("s18_pt_warrants_nbws", "pt_warrants"): "Ir_54_PtWarrants",
    ("s18_pt_warrants_nbws", "nbw_execution"): "Ir_54_NbwExecution",
    ("s19_nbw_pending", "nbw_pending"): "Ir_54_NbwPending",
    ("s20_sureties", "sureties"): "Ir_54_Sureties",
    ("s21_jail_stay", "jail"): "Ir_54_JailStay",
    ("s22_new_gang_formation", "gang"): "Ir_54_NewGang",
    ("s23_conviction_acquittals", "convictions"): "Ir_54_Convictions",
    ("s25_types_of_drugs_sold", "drugs"): "Ir_54_DrugsSold",
    ("s26_consumers", "consumers"): "Ir_54_Consumers",
    ("s28_source_of_procurement", "suppliers"): "Ir_54_Suppliers",
    ("s29_financial_history", "financial"): "Ir_54_FinancialHistory",
    ("s30_sim_details", "sims"): "Ir_54_SimDetails",
    ("s31_legal_support", "advocates"): "Ir_54_LegalSupport",
}
EXISTING_CHILD = {"Ir_54_PreviousCases"}
# template column -> the column that already exists in Ir_54_PreviousCases (the others are added)
PREVIOUS_CASES_EXISTING = {"cr_no": "Previous_Cr_No", "section_of_law": "Previous_Section_of_Law",
                           "ps": "previous_police_station", "dist_unit_division": "Previous_District_Commissionerate"}


def _title(key: str) -> str:
    return "_".join(w[:1].upper() + w[1:] for w in key.split("_"))


def main_columns() -> List[Tuple[str, str, FieldSpec]]:
    """(column on ir_54_data, section key, field) for every single-value template field IR-54 has no column for."""
    out = []
    for sec in SECTIONS:
        short = SECTION_SHORT.get(sec.key)
        if not short:
            continue
        for f in sec.fields:
            if f.key in COVERED.get(sec.key, ()):
                continue
            key = f.key[len(short) + 1:] if f.key.startswith(short.lower() + "_") else f.key  # "Family" + family_stay_together
            out.append((f"{short}_{_title(key)}", sec.key, f))
    return out


def child_columns(section_key: str, table_key: str) -> List[Tuple[str, str, FieldSpec]]:
    """(column, template column key, field) of one child table."""
    name = CHILD_TABLES[(section_key, table_key)]
    sec = next(s for s in SECTIONS if s.key == section_key)
    table = next(t for t in sec.tables if t.key == table_key)
    header = {h.lower() for h in HEADER_KEY} | {"row_no", *AUDIT_COLUMNS}
    cols = []
    for c in table.columns:
        if name in EXISTING_CHILD:
            col = PREVIOUS_CASES_EXISTING.get(c.key) or _title(c.key)
        else:
            col = _title(c.key)
            if col.lower() in header:
                col = "Row_" + col
        cols.append((col, c.key, c))
    return cols


def child_tables() -> Dict[str, List[Tuple[str, str, str, FieldSpec]]]:
    """table -> [(section key, table key, ...)] flattened as {name: [(column, template key, kind, spec)]} with its source."""
    return {name: child_columns(sk, tk) for (sk, tk), name in CHILD_TABLES.items()}


# ---- reading values out of the template JSON ---------------------------------------------------------------------------
def flatten_value(raw: Any) -> Optional[str]:
    """A template value as one text: text as is; a choice -> the selected option(s) and what the report wrote besides."""
    if raw is None:
        return None
    if isinstance(raw, dict):
        sel = raw.get("selected")
        parts = list(sel) if isinstance(sel, (list, tuple)) else ([sel] if sel else [])
        if raw.get("other"):
            parts.append(str(raw["other"]))
        text = ", ".join(str(p) for p in parts if p)
    elif isinstance(raw, (list, tuple)):
        text = ", ".join(str(p) for p in raw if p)
    else:
        text = str(raw)
    text = re.sub(r"[ \t]+", " ", text).strip()
    return text or None


def main_values(std: Dict[str, Any]) -> Dict[str, str]:
    """{new ir_54_data column: value} for every template field the report filled."""
    out: Dict[str, str] = {}
    sections = std.get("sections") or {}
    for col, sk, f in main_columns():
        v = flatten_value((sections.get(sk) or {}).get(f.key))
        if v is not None:
            out[col] = v
    return out


def child_rows(std: Dict[str, Any]) -> Dict[str, List[Dict[str, str]]]:
    """{child table: [{column: value}, ...]} for every table section that has at least one filled row."""
    out: Dict[str, List[Dict[str, str]]] = {}
    sections = std.get("sections") or {}
    for (sk, tk), name in CHILD_TABLES.items():
        cols = child_columns(sk, tk)
        rows = []
        for raw in (sections.get(sk) or {}).get(tk) or []:
            rec = {col: flatten_value(raw.get(ck)) for col, ck, _f in cols}
            rec = {k: v for k, v in rec.items() if v}
            data = {k: v for k, v in rec.items() if k != "Relation"}  # a fixed 'Father' label alone is not data
            if data:
                rows.append(rec)
        if rows:
            out[name] = rows
    return out
