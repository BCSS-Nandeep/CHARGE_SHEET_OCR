"""Deterministic reader for an interrogation report (no model): the fast path for the batch.

It plugs in exactly where the local VLM would: ``app.ir_standard.mapper.map_markdown`` asks the model for one JSON
object per section. Here a rule reader builds that same object from the section's own evidence (ticks, bold, label/value
rows, table columns), and the existing ``build_standard`` validator then checks it as it always does: values that are not
in the report are dropped, choices the report does not mark are dropped, and everything doubtful gets a review flag.

Imports ``app.ir_standard`` (IR_OCR host); use it from the IR worker only.
"""

from __future__ import annotations

import difflib
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.ir_standard.evidence import EvidenceIndex, clean_cell, html_tables_to_markdown, match_field, parse_mark
from app.ir_standard.mapper import parse_narrative
from app.ir_standard.matching import is_blank, snap_option
from app.ir_standard.schema import MULTI, SECTIONS, SINGLE, FieldSpec, SectionSpec, TableSpec
from app.ir_standard.sectioner import split_sections
from app.ir_standard.validator import _option_evidence, build_standard

_TICKS = "☑☒✓✔"


# ---------------------------------------------------------------------------------------------------------------------
# fields
# ---------------------------------------------------------------------------------------------------------------------
def _choice_answer(f: FieldSpec, index: EvidenceIndex) -> Any:
    written = index.written_answer(f)
    if written is not None:
        return None if is_blank(written) else written
    marks = index.marks_for(f)
    if not marks:
        return None
    agg = _option_evidence(f, marks)
    ticked = [a for a in agg.values() if a["box"] == "ticked"]
    if ticked:
        sel = [a["option"] for a in ticked]
        return {"selected": sel if f.kind == MULTI else sel, "evidence": "tick"}
    bolds = [a for a in agg.values() if a["bold"]]
    if (f.kind == SINGLE and len(bolds) == 1) or (f.kind == MULTI and bolds):
        return {"selected": [a["option"] for a in bolds], "evidence": "bold"}
    if not bolds:
        # nothing among the template's options is marked, but the report wrote its own answer in bold
        # (a bold word that is not one of the listed options): keep it as written (the validator files it under "other")
        written = {m.label for m in marks if m.bold and len(m.label) >= 3 and snap_option(m.label, f.options) is None
                   and not is_blank(m.label)}
        if len(written) == 1:
            return {"selected": [next(iter(written))], "evidence": "bold"}
    return None  # nothing marked (or only a written Yes): the validator flags what the report marks weakly


def _text_answer(f: FieldSpec, index: EvidenceIndex) -> Optional[str]:
    one = index.single_text(f)
    if one is not None:
        return None if is_blank(one) else one
    many = index.text_for(f)
    if many is None or is_blank(many):
        return None
    return many.strip()


# ---------------------------------------------------------------------------------------------------------------------
# tables
# ---------------------------------------------------------------------------------------------------------------------
def _alnum(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def _match_col(cell: str, table: TableSpec) -> Optional[FieldSpec]:
    """The column a header cell names. ``match_field`` drops "(...)" text, which loses short labels such as
    "MO (description)", so the whole printed text is tried as well."""
    f = match_field(cell, table.columns)
    if f is not None:
        return f
    whole = _alnum(re.sub(f"[{_TICKS}☐□]", "", clean_cell(cell)))
    if len(whole) < 3:
        return None
    for c in table.columns:
        lab = _alnum(c.label)
        if whole == lab or (len(whole) >= 5 and difflib.SequenceMatcher(None, whole, lab).ratio() >= 0.85):
            return c
    return None


def _header_map(row: List[str], table: TableSpec) -> Dict[int, FieldSpec]:
    out: Dict[int, FieldSpec] = {}
    used = set()
    for ci, cell in enumerate(row):
        f = _match_col(cell, table)
        if f is not None and f.key not in used:
            out[ci] = f
            used.add(f.key)
    return out


def _find_header(rows: List[List[str]], table: TableSpec) -> Tuple[Optional[int], Dict[int, FieldSpec]]:
    need = min(2, len(table.columns))
    for ri, row in enumerate(rows[:4]):
        hm = _header_map(row, table)
        if len(hm) >= need:
            return ri, hm
    return None, {}


def _all_lines_are_options(cell: str, col: FieldSpec) -> bool:
    lines = [ln for ln in re.split(r"<br>|\n", cell) if clean_cell(ln)]
    if not lines or len(lines) > len(col.options) + 1:
        return False
    return all(snap_option(parse_mark(ln).label, col.options) is not None for ln in lines)


def _cell_value(col: FieldSpec, cell: str) -> Any:
    text = clean_cell(cell)
    if is_blank(text):
        return None
    if col.kind in (SINGLE, MULTI):
        lines = [ln for ln in re.split(r"<br>|\n", cell) if ln.strip()]
        marks = [parse_mark(ln) for ln in lines]
        ticked = [m.label for m in marks if m.box == "ticked"]
        if ticked:
            return {"selected": ticked, "evidence": "tick"}
        bold = [m.label for m in marks if m.bold and snap_option(m.label, col.options) is not None]
        if (col.kind == SINGLE and len(bold) == 1) or (col.kind == MULTI and bold):
            return {"selected": bold, "evidence": "bold"}
        if all(snap_option(m.label, col.options) is not None for m in marks):
            return None  # the printed option list with nothing marked: no answer, not "Yes No"
        return text
    return text


def _table_rows(table: TableSpec, index: EvidenceIndex, taken: set) -> List[Dict[str, Any]]:
    best: Optional[Tuple[int, int, int, Dict[int, FieldSpec]]] = None  # (score, table#, header row#, map)
    for ti, rows in enumerate(index._rows):  # noqa: SLF001 - the parsed tables of this section
        if ti in taken:
            continue
        hr, hm = _find_header(rows, table)
        if hr is None:
            continue
        score = len(hm)
        if best is None or score > best[0]:
            best = (score, ti, hr, hm)
    if best is None:
        return []
    _, ti, hr, hm = best
    taken.add(ti)
    out: List[Dict[str, Any]] = []
    for row in index._rows[ti][hr + 1:]:  # noqa: SLF001
        if len(_header_map(row, table)) >= max(2, len(hm) - 1):
            continue  # a repeated header row
        rec: Dict[str, Any] = {}
        # Yes/No and Alive/Dead style columns take the cell whose lines are THEIR options, wherever it sits: a row
        # whose long text cell swallowed its neighbours shifts everything left (the family table does this).
        claimed: Dict[int, int] = {}  # cell index -> header index of the choice column that owns it
        for hci, col in hm.items():
            if col.kind not in (SINGLE, MULTI):
                continue
            for ci, cell in enumerate(row):
                if ci in claimed or not clean_cell(cell) or not _all_lines_are_options(cell, col):
                    continue
                if ci == hci or hci >= len(row) or not _all_lines_are_options(row[hci], col):
                    claimed[ci] = hci
                    break
        for hci, col in hm.items():
            if col.kind in (SINGLE, MULTI):
                src = next((ci for ci, h in claimed.items() if h == hci), None)
                if src is not None:
                    v = _cell_value(col, row[src])
                    if v is not None:
                        rec[col.key] = v
                continue
            if hci < len(row) and hci not in claimed:
                v = _cell_value(col, row[hci])
                if v is not None:
                    rec[col.key] = v
        if table.fixed_rows and table.columns[0].key not in rec:
            first = next((clean_cell(c) for c in row[:3] if clean_cell(c) and not re.fullmatch(r"[\d.\s)]+", clean_cell(c))), None)
            if first:
                rec[table.columns[0].key] = first
        data_keys = [k for k in rec if not (table.fixed_rows and k == table.columns[0].key)]
        if data_keys:
            out.append(rec)
    return out


# ---------------------------------------------------------------------------------------------------------------------
# sections
# ---------------------------------------------------------------------------------------------------------------------
def read_section(spec: SectionSpec, index: EvidenceIndex) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for f in spec.fields:
        v = _choice_answer(f, index) if f.kind in (SINGLE, MULTI) else _text_answer(f, index)
        if v not in (None, "", [], {}):
            out[f.key] = v
    taken: set = set()
    for t in spec.tables:
        rows = _table_rows(t, index, taken)
        if rows:
            out[t.key] = rows
    if spec.key == "s30_sim_details":
        for r in out.get("sims", []):  # "…, TC NAME: <caller name>, -" sits at the end of the SDR cell
            sdr = r.get("sdr")
            if isinstance(sdr, str) and not r.get("true_caller_name"):
                m = re.search(r",?\s*TC\s*NAME\s*:\s*([^,\-][^,]*)", sdr, re.I)
                if m:
                    r["true_caller_name"] = m.group(1).strip()
    return out


# Gate: fewer than this many of the 32 numbered Annexure-11 sections → treat as a non-IR document
# unless ``looks_like_interrogation_report`` finds an older/alternate IR field-list template.
WRONG_DOCUMENT_SECTION_MAX = 2

# Title line (OCR often drops one 'r': "Interogation"). Alternate templates omit Annexure-11 headings
# but still open with this and a long a/b/c particulars block.
_IR_TITLE_RE = re.compile(r"\binterro?gation\s+reports?\b", re.I)

# Field labels common to both Annexure-11 and older DOPAMS IR forms (English OCR text).
_IR_FIELD_MARKERS: Tuple[re.Pattern, ...] = tuple(
    re.compile(p, re.I)
    for p in (
        r"\balias\b",
        r"father'?s?\s*name|father\s*/\s*guardian",
        r"present\s+address",
        r"permanent\s+address",
        r"identification\s+marks?",
        r"marital\s+status",
        r"brief\s+facts\s+of\s+the\s+case",
        r"family\s+tree",
        r"cases?\s+confessed|now\s+cases\s+confessed",
        r"descriptive\s+rolls?",
        r"\baadha?r\b",
        r"phone\s*/\s*cell\s+number\s+used|cell\s+no\.?\s*used\s+by\s+the\s+accused",
        r"life\s+history|background\s*/\s*role",
        r"name,?\s*designation\s+of\s+the\s+interrogator",
        r"native\s+place",
        r"living\s+status",
        r"education\s+(details|qualifications)",
        r"full\s+name\s+with\s+alias",
        r"local\s+person\(s\)\s+details",
    )
)


def count_numbered_sections_found(text: str) -> Tuple[int, int]:
    """How many numbered Annexure-11 sections ``split_sections`` finds in ``text``, and how many exist in total."""
    chunks, _ = split_sections(html_tables_to_markdown(text or ""))
    total = sum(1 for s in SECTIONS if s.number)
    found = sum(1 for s in SECTIONS if s.number and s.key in chunks)
    return found, total


def mentions_interrogation_report(text: str) -> bool:
    """True when the document text explicitly names an interrogation report (OCR may drop one 'r')."""
    return bool(_IR_TITLE_RE.search(text or ""))


def looks_like_interrogation_report(text: str) -> bool:
    """True for real IRs that are not Annexure-11-shaped (older a/b/c field lists, scanned OCR).

    Requires an explicit IR title plus several classic field labels. Mapping still uses only values
    present in the text — nothing is inferred to fill gaps.
    """
    raw = text or ""
    if not mentions_interrogation_report(raw):
        return False
    hits = sum(1 for pat in _IR_FIELD_MARKERS if pat.search(raw))
    return hits >= 3


def wrong_document_gate(text: str) -> Optional[Dict[str, Any]]:
    """Return a ``wrong_document_type`` flag when ``text`` is unlikely to be an interrogation report; else None.

    Rules (all apply; first failure wins):
    1. The document must explicitly mention an interrogation report (no title → reject).
    2. Else Annexure-11 numbered sections, or an older field-list IR shape, must be present.
    Mapping never invents missing fields — only values found in the document are kept.
    """
    raw = text or ""
    found, total = count_numbered_sections_found(raw)
    if not mentions_interrogation_report(raw):
        return {
            "section": None,
            "path": None,
            "code": "wrong_document_type",
            "detail": ("document text does not mention an interrogation report; "
                       "rejecting under the explicit-title criterion "
                       f"(also only {found} of {total} Annexure-11 sections matched)"),
            "found_numbered": found,
            "total_numbered": total,
            "reason": "missing_interrogation_report_mention",
        }
    if found > WRONG_DOCUMENT_SECTION_MAX:
        return None
    if looks_like_interrogation_report(raw):
        return None
    return {
        "section": None,
        "path": None,
        "code": "wrong_document_type",
        "detail": (f"only {found} of {total} template sections were found; this document "
                   "likely is not an Annexure-11 Interrogation Report"),
        "found_numbered": found,
        "total_numbered": total,
        "reason": "insufficient_annexure11_sections",
    }


def is_wrong_document(standard_or_flags: Any) -> bool:
    """True when a standard_ir object (or a flat review_flags list of codes/dicts) carries ``wrong_document_type``."""
    if isinstance(standard_or_flags, dict):
        flags = standard_or_flags.get("review_flags") or []
    else:
        flags = standard_or_flags or []
    for f in flags:
        if f == "wrong_document_type":
            return True
        if isinstance(f, dict) and f.get("code") == "wrong_document_type":
            return True
    return False


def rule_map_markdown(
    markdown: str,
    evidence_source: str = "docx_native",
    progress: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Standard IR JSON for a report given as markdown, read by rules instead of the model."""
    chunks, not_found = split_sections(html_tables_to_markdown(markdown))
    raw: Dict[str, Optional[dict]] = {}
    indexes: Dict[str, EvidenceIndex] = {}

    narrative = chunks.get("s00_narrative", "")
    if narrative:
        raw["s00_narrative"] = parse_narrative(narrative)

    todo = [s for s in SECTIONS if s.number and s.key in chunks]
    for i, spec in enumerate(todo, start=1):
        if progress:
            progress(f"Reading section {spec.number} ({i} of {len(todo)})")
        index = EvidenceIndex(spec, chunks[spec.key], evidence_source)
        indexes[spec.key] = index
        raw[spec.key] = read_section(spec, index)

    result = build_standard(raw, not_found=not_found, indexes=indexes)
    gate = wrong_document_gate(markdown)
    if gate:
        # almost none of the 32 template sections matched: this is very likely a different document type filed
        # under 'interrogation/INTERROGATION_REPORT' by mistake (a court surrender form, a notice of appearance, ...),
        # not an ordinary extraction failure on a real Annexure-11 report -- make that visibly distinct from a
        # genuine low-confidence empty result instead of letting it look like one
        result["review_flags"].append(gate)
    if narrative and not (raw.get("s00_narrative") or {}).get("part1_facts"):
        result["review_flags"].append(
            {"section": "s00_narrative", "path": "s00_narrative.part1_facts", "code": "missing_required",
             "detail": "Facts of the case (Part-I) were not found"}
        )
    result["reader"] = "rules"
    return result
