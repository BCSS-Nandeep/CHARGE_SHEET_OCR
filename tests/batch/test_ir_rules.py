"""The rule reader on a generated, template-shaped Word report (no real document, no model)."""

from pathlib import Path

import pytest

docx = pytest.importorskip("docx")

from app.ir_standard.docx_markdown import docx_to_markdown  # noqa: E402
from ocr_batch import irmap  # noqa: E402
from ocr_batch.ir_rules import rule_map_markdown  # noqa: E402


def _table(doc, rows):
    t = doc.add_table(rows=len(rows), cols=len(rows[0]))
    for r, row in enumerate(rows):
        for c, text in enumerate(row):
            cell = t.cell(r, c)
            cell.text = ""
            for i, part in enumerate(text.split("**")):  # text between ** ** is bold
                if part:
                    cell.paragraphs[0].add_run(part).bold = bool(i % 2)


def _report(path: Path) -> Path:
    d = docx.Document()
    d.add_paragraph("Interrogation Report")
    d.add_paragraph("1. INDIVIDUAL PARTICULARS")
    _table(d, [["1.", "First name", "Ravi Kumar"], ["2.", "Father", "Suresh"], ["3.", "Age", "30"],
               ["4.", "Nationality", "India"], ["5.", "Present address", "H.No 1, Alwal"]])
    d.add_paragraph("2. UNIQUE IDENTIFIERS")
    _table(d, [["1.", "Mobile number", "9876543210"], ["2.", "PAN card", ""]])
    d.add_paragraph("4. SOCIO / ECONOMIC PROFILE")
    _table(d, [["", "Marital Status", "Married", "**Unmarried**", ""], ["", "Occupation", "Govt Job", "Student", "**Hawker**"]])
    d.add_paragraph("16. ARREST PARTICULARS")
    _table(d, [["", "Date of arrest", "07-08-2025"], ["", "Crime No. & Sec of law", "166/2025"],
               ["", "Police Station", "Alwal PS"], ["", "Dist/Unit", "Medchal"]])
    d.add_paragraph("24. PRESENT WHEREABOUTS")
    _table(d, [["a", "☐ In jail", "From Where sent", "Crime No."], ["d", "☐ **Normal life**", "", ""]])
    d.save(path)
    return path


def test_reads_labelled_rows_bold_choices_and_blank_cells(tmp_path):
    md = docx_to_markdown(_report(tmp_path / "ir.docx"))
    std = rule_map_markdown(md)
    s = std["sections"]
    assert s["s01_individual_particulars"]["name_first"] == "Ravi Kumar"
    assert s["s01_individual_particulars"]["father_name"] == "Suresh"
    assert s["s02_unique_identifiers"]["mobile_number"] == "9876543210"
    assert s["s02_unique_identifiers"]["pan_card"] is None  # an empty cell stays empty
    assert s["s16_arrest_particulars"]["police_station"] == "Alwal PS"
    # bold marks the answer; a column heading ("From Where sent") is never taken as a value
    assert s["s24_present_whereabouts"]["status"]["selected"] == "Normal life"
    assert s["s24_present_whereabouts"]["jail_from_where_sent"] in (None, "")
    # a bold word that is not a listed option is kept as written, not dropped and not replaced by an option
    occ = s["s04_socio_economic_profile"]["occupation"]
    assert occ["selected"] is None and occ["other"] == "Hawker"


def test_end_to_end_ir54_columns(tmp_path):
    std = rule_map_markdown(docx_to_markdown(_report(tmp_path / "ir.docx")))
    m = irmap.to_ir54(std, {"cctns_ps_name": "Alwal", "cctns_district": "Medchal"})
    main = m["main"]
    assert main["Name_of_Accused"] == "Ravi Kumar" and main["Father_Name"] == "Suresh"
    assert main["Nationality"] == "Indian" and main["Mobile_No"] == "9876543210"
    assert main["Cr_No"] == "166/2025"
    assert main["Police_Station"] == "Alwal" and m["provenance"]["Police_Station"].startswith("cctns:")
    assert m["ocr_values"]["Police_Station"] == "Alwal PS"
    assert "PAN_No" not in main and "Aadhar_No" not in main  # nothing printed, nothing invented


def test_text_that_is_not_in_the_report_is_removed_by_the_validator(tmp_path):
    md = docx_to_markdown(_report(tmp_path / "ir.docx"))
    std = rule_map_markdown(md)
    # every non-empty text value of section 1 can be found in the report text
    for key, value in std["sections"]["s01_individual_particulars"].items():
        if isinstance(value, str):
            assert value.lower() in md.lower(), key


def test_a_document_that_is_not_an_interrogation_report_is_flagged_not_silently_emptied():
    """A different form filed under the same attachment category (an arrest/court surrender form, a notice of
    appearance, ...) matches almost none of the 32 template sections. That must be visibly distinct from an
    ordinary low-confidence empty result on a real IR-54 report, not indistinguishable from one."""
    md = ("ARREST/COURT SURRENDER FORM\n\nPolice Station: Alwal PS\nFIR No.: 166/2025\n"
          "Alphanumeric Code of the accused: ABC123\n")
    std = rule_map_markdown(md)
    flags = [f for f in std["review_flags"] if f["code"] == "wrong_document_type"]
    assert len(flags) == 1
    assert flags[0].get("reason") == "missing_interrogation_report_mention"
    assert "does not mention an interrogation report" in flags[0]["detail"]


def test_a_normal_report_is_never_flagged_as_the_wrong_document_type(tmp_path):
    md = docx_to_markdown(_report(tmp_path / "ir.docx"))
    std = rule_map_markdown(md)
    assert not [f for f in std["review_flags"] if f["code"] == "wrong_document_type"]


def test_wrong_document_gate_helper_matches_the_rule_reader():
    from ocr_batch.ir_rules import is_wrong_document, wrong_document_gate

    other = "ARREST/COURT SURRENDER FORM\n\nPolice Station: Alwal PS\nFIR No.: 166/2025\n"
    gate = wrong_document_gate(other)
    assert gate is not None and gate["code"] == "wrong_document_type"
    assert gate.get("reason") == "missing_interrogation_report_mention"
    assert is_wrong_document({"review_flags": [gate]})
    assert is_wrong_document(["wrong_document_type"])


def test_no_interrogation_report_mention_rejects_even_with_section_like_headings():
    """Additional criterion: without an explicit IR title, reject — do not infer document type."""
    from ocr_batch.ir_rules import wrong_document_gate

    # Looks section-shaped but never says interrogation report
    md = (
        "1. INDIVIDUAL PARTICULARS\nFirst name: Ravi\n"
        "2. UNIQUE IDENTIFIERS\nMobile number: 9876543210\n"
        "16. ARREST PARTICULARS\nPolice Station: Alwal PS\n"
    )
    gate = wrong_document_gate(md)
    assert gate is not None and gate["reason"] == "missing_interrogation_report_mention"


def test_older_field_list_ir_is_not_gated_as_wrong_document():
    """Real IRs that omit Annexure-11 section titles (a/b/c particulars forms) must still pass the gate."""
    from ocr_batch.ir_rules import looks_like_interrogation_report, wrong_document_gate

    # Shape of 001d4f32 (OCR typo Interogation) — Ramagundam-style particulars form
    messy = (
        "Interogation Report of CCI-2\nRecorded by\nat Police Station Ramagundam.\n"
        "a) Alias if any\nb) Height\nd) Identification Marks\ne) Marital status\n"
        "f) Father's Name\nk) Present Address\nl) Permanent Address\n"
        "INTERROGATION REPORT\na) Brief facts of the case:- Remand Report\n"
        "b) Complete Details of Father and Mother:- (FAMILY TREE)\n"
        "NOW CASES CONFESSED\nCr.No.\nSec.of law\n"
    )
    # Shape of 00016bb4 — numbered field list IR
    numbered = (
        "Interrogation Report of Ghantekampu Durgha Prasad S/o Venkanna, Age: 20 Years\n"
        "2. Full Name with Alias\n3. Father/Guardian Name with Alias\n"
        "7. Descriptive Rolls\nIdentification Marks\n"
        "8 Permanent Address with Police station\n9 Present Address with Police station\n"
        "13 Local Person(s) details (who can identify the accused)\n"
        "LIFE HISTORY/BACKGROUND/ROLE/PART IN THE COMMISSION OF OFFENCE:\n"
    )
    assert looks_like_interrogation_report(messy)
    assert looks_like_interrogation_report(numbered)
    assert wrong_document_gate(messy) is None
    assert wrong_document_gate(numbered) is None
    assert wrong_document_gate("ARREST/COURT SURRENDER FORM\nFIR No.: 1\n") is not None
