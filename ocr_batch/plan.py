"""DRY RUN of the IR-54 loader: decides, for every IR result, what WOULD happen to the IR-54 table, and writes nothing.

    python -m ocr_batch plan [--limit N] [--out plan.jsonl]

Rules (the same ones the loader will have to follow):
* the crime is found by crime number + police station (the crime number alone is shared by several stations); the accused
  is then picked by name. Exactly one matching row -> ``fill_existing``; several equally good -> ``flag_ambiguous`` (nothing
  is written); none -> ``stage_new`` (goes to staging, marked OCR / needs review, never straight into the live table);
* an existing row is never replaced or deleted: only columns that are EMPTY (NULL, blank, 'nan', 'N/A', '-', 1900-01-01) are
  filled, and only from a value that passed validation. The key columns are never touched;
* a column that already holds a value is left alone. Where the report disagrees it is listed as a ``conflict`` for a person;
  an existing value damaged by Excel (``9.9E+11``) is listed as a ``damaged`` candidate, not overwritten.

Needs read-only database access (``ocr_batch.manifest.connect_readonly``). The pure functions below need nothing.
"""

from __future__ import annotations

import collections
import glob
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ocr_batch import validate as V
from ocr_batch.irmap import MAIN_COLUMNS

# identity / key columns: used to FIND a row, never changed
KEY_COLUMNS = ("Cr_No", "Police_Station", "District_Commissionerate", "Name_of_Accused", "IR_of_Accused")
# Passport_No lives in the separate ir_db."Ir_54_passport" table, not in ir_54_data: it is planned with the child tables, not here
FILLABLE = tuple(c for c in MAIN_COLUMNS if c not in KEY_COLUMNS and c != "Passport_No")
MATCH_PS = 0.6        # police-station similarity needed to call two rows the same crime (CCTNS vs IR-54 spellings differ)
MATCH_NAME = 0.6
TIE = 0.05            # two candidates this close = ambiguous


def agree(col: str, a: Any, b: Any) -> bool:
    """Do two non-empty values say the same thing? (tolerant of spacing, case, number formats)"""
    a, b = str(a), str(b)
    if col in ("Name_of_Accused", "Father_Name"):
        return V.name_similarity(a, b) >= 0.8
    if col == "DOB_Age":
        nodate = lambda s: re.sub(r"\d{1,4}[./-]\d{1,2}[./-]\d{2,4}", " ", s)  # noqa: E731
        x, y = re.search(r"\d+", nodate(a)), re.search(r"\d+", nodate(b))
        return bool(x and y and abs(int(x.group()) - int(y.group())) <= 1)
    if col == "Mobile_No":
        sa, sb = set(V.normalize_mobiles(a)), set(V.normalize_mobiles(b))
        return (not sa or not sb) or sa <= sb or sb <= sa
    if col == "Aadhar_No":
        return (V.normalize_aadhaar(a) or re.sub(r"\D", "", a)) == (V.normalize_aadhaar(b) or re.sub(r"\D", "", b))
    if col == "PAN_No":
        return (V.normalize_pan(a) or a.upper().strip()) == (V.normalize_pan(b) or b.upper().strip())
    if col == "Date_of_Report":
        return str(V.parse_date(a)) == str(V.parse_date(b))
    ta, tb = set(V.norm_text(a).split()), set(V.norm_text(b).split())
    return bool(ta and tb) and len(ta & tb) / min(len(ta), len(tb)) >= 0.7


def find_matches(rows: List[Dict[str, Any]], cr_key: Optional[str], ps: Optional[str], name: Optional[str]) -> List[Tuple[float, Dict[str, Any]]]:
    """Rows of the same crime (crime number + police station) and the same accused, best first."""
    out: List[Tuple[float, Dict[str, Any]]] = []
    for r in rows:
        if cr_key is None or V.fir_key(r.get("Cr_No")) != cr_key:
            continue
        ps_sim = V.ps_similarity(r.get("Police_Station"), ps) if ps else 0.0
        nm_sim = V.name_similarity(r.get("Name_of_Accused"), name) if name else 0.0
        if ps_sim >= MATCH_PS and nm_sim >= MATCH_NAME:
            out.append((round(ps_sim * 0.4 + nm_sim * 0.6, 3), r))
    return sorted(out, key=lambda x: -x[0])


def plan_fill(existing: Dict[str, Any], proposal: Dict[str, Any], existing_columns=None, extra: Tuple[str, ...] = ()) -> Dict[str, Any]:
    """What would be copied into ONE existing row. ``proposal`` = values the REPORT itself gave (validated).
    ``extra`` = further fillable columns (the template columns, crime_id / person_id)."""
    fills: Dict[str, Any] = {}
    conflicts: Dict[str, Tuple[str, str]] = {}
    damaged: List[str] = []
    needs_column: List[str] = []
    cols = set(existing_columns) if existing_columns is not None else set(existing)
    for col in list(FILLABLE) + [c for c in extra if c not in FILLABLE]:
        new = proposal.get(col)
        if V.is_empty(new):
            continue
        if col not in cols:
            needs_column.append(col)   # the live table has no such column yet (needs the schema change first)
            fills[col] = new
            continue
        old = existing.get(col)
        if V.is_empty(old):
            fills[col] = new
        elif V.looks_sci_notation(old):
            damaged.append(col)
        elif not agree(col, new, old):
            conflicts[col] = (str(old)[:60], str(new)[:60])
    return {"fills": fills, "conflicts": conflicts, "damaged": damaged, "needs_column": needs_column}


HEADER_FOR_TARGET = ("IR_of_Accused", "District_Commissionerate", "Police_Station", "Cr_No", "Section_of_Law", "Name_of_Accused", "Father_Name")


def proposal_of(result: Dict[str, Any]) -> Tuple[Dict[str, Any], Tuple[str, ...]]:
    """Everything the report can put into ir_54_data: the IR-54 columns it filled, the template columns (when the stored
    template JSON is present and the template module is importable) and the CCTNS ids. Returns (values, extra columns)."""
    meta = result.get("meta") or {}
    prop = dict((result.get("ir54") or {}).get("ocr_values") or {})
    extra: Tuple[str, ...] = ()
    std = result.get("standard_ir")
    if std:
        try:
            from ocr_batch import template_cols as T  # needs the IR interpreter (imports app.ir_standard)

            tv = T.main_values(std)
            prop.update(tv)
            extra += tuple(tv)
        except ImportError:
            pass
    for k in ("crime_id", "person_id"):
        if meta.get(k):
            prop[k] = meta[k]
            extra += (k,)
    return prop, extra


def decide(result: Dict[str, Any], rows_of_crime: List[Dict[str, Any]], existing_columns=None, include_row: bool = False) -> Dict[str, Any]:
    """The whole decision for one IR result."""
    meta = result.get("meta") or {}
    ir54 = result.get("ir54") or {}
    ocr, extra = proposal_of(result)
    cr_key = V.fir_key(meta.get("cctns_fir_num")) or V.fir_key(ocr.get("Cr_No"))
    ps = meta.get("cctns_ps_name") or ocr.get("Police_Station")
    name = meta.get("cctns_person_name") or ocr.get("Name_of_Accused")
    base = {"job_id": result.get("job_id"), "cr_no": cr_key, "police_station": ps, "confidence": (result.get("validation") or {}).get("confidence")}
    if not cr_key or not ps:
        return {**base, "action": "flag_unresolved", "why": "no crime number / police station to find the crime by"}
    cands = find_matches(rows_of_crime, cr_key, ps, name)
    if not cands:
        return {**base, "action": "stage_new", "columns": sorted(ir54.get("main", {}))}
    if len(cands) > 1 and cands[0][0] - cands[1][0] < TIE:
        return {**base, "action": "flag_ambiguous", "candidates": len(cands), "why": "several rows fit equally well; nothing written"}
    row = cands[0][1]
    detail = plan_fill(row, ocr, existing_columns, extra)
    action = "fill_existing" if detail["fills"] else "no_change"
    out = {**base, "action": action, "match_score": cands[0][0], **detail, "target": {h: row.get(h) for h in HEADER_FOR_TARGET}}
    if include_row:
        out["_row"] = row  # carries _ctid, used by the loader to lock and update exactly this row
    return out


def fetch_rows(cur, cr_key: str, with_ctid: bool = False) -> List[Dict[str, Any]]:
    no, yr = cr_key.split("/")
    cur.execute(f"""SELECT {'ctid::text AS _ctid, ' if with_ctid else ''}* FROM ir_db.ir_54_data
                   WHERE regexp_replace(coalesce("Cr_No",''), '[^0-9/]', '', 'g') IN (%s, %s)""", (f"{int(no)}/{yr}", f"{int(no):03d}/{yr}"))
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def main(settings, limit: Optional[int] = None, out: Optional[str] = None) -> int:
    from ocr_batch import manifest

    paths = sorted(glob.glob(str(settings.output_dir / "ir" / "**" / "result.json"), recursive=True))
    if limit:
        paths = paths[:limit]
    if not paths:
        print(f"no IR results under {settings.output_dir / 'ir'}")
        return 1
    conn = manifest.connect_readonly(settings)
    out_path = Path(out) if out else settings.data_dir / "ir54_plan.jsonl"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    actions = collections.Counter()
    fills = collections.Counter()
    conflicts = collections.Counter()
    damaged = collections.Counter()
    needs = collections.Counter()
    try:
        with conn.cursor() as cur, open(out_path, "w", encoding="utf-8") as fh:
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema='ir_db' AND table_name='ir_54_data'")
            existing_columns = [r[0] for r in cur.fetchall()]
            for p in paths:
                result = json.load(open(p, encoding="utf-8"))
                meta = result.get("meta") or {}
                if "ocr_values" not in (result.get("ir54") or {}) and result.get("standard_ir"):
                    from ocr_batch import irmap  # result written by an older mapper: re-map from the stored template

                    result["ir54"] = irmap.to_ir54(result["standard_ir"], meta)
                key = V.fir_key(meta.get("cctns_fir_num")) or V.fir_key((result.get("ir54") or {}).get("ocr_values", {}).get("Cr_No"))
                rows = fetch_rows(cur, key) if key else []
                d = decide(result, rows, existing_columns)
                actions[d["action"]] += 1
                for c in d.get("fills", {}):
                    fills[c] += 1
                for c in d.get("conflicts", {}):
                    conflicts[c] += 1
                for c in d.get("damaged", []):
                    damaged[c] += 1
                for c in d.get("needs_column", []):
                    needs[c] += 1
                fh.write(json.dumps(d, ensure_ascii=False, default=str) + "\n")
    finally:
        conn.rollback()
        conn.close()
    print(json.dumps({"reports": len(paths), "actions": dict(actions), "would_fill_by_column": dict(fills.most_common()),
                      "conflicts_left_for_a_person": dict(conflicts.most_common()), "existing_values_damaged_not_touched": dict(damaged),
                      "columns_that_need_the_schema_change_first": dict(needs), "plan_file": str(out_path)}, indent=2))
    print("DRY RUN: nothing was written to any database.")
    return 0
