"""Dry-run loader rules (pure functions, synthetic rows) and the generated schema (no database)."""

import pytest

from ocr_batch import plan


def _row(**kw):
    base = {"Cr_No": "742/2025", "Police_Station": "Alwal", "Name_of_Accused": "Ravi Kumar", "Father_Name": "Suresh",
            "Mobile_No": "", "Aadhar_No": None, "PAN_No": "nan", "occupation": "Driver", "Nationality": "Indian",
            "DOB_Age": "30", "Present_Address": "H.No 1 Alwal"}
    base.update(kw)
    return base


def _result(**ocr):
    meta = {"cctns_fir_num": "742/2025", "cctns_ps_name": "Alwal PS", "cctns_person_name": "Ravi Kumar"}
    return {"job_id": "j1", "meta": meta, "validation": {"confidence": "high"},
            "ir54": {"ocr_values": ocr, "main": dict(ocr)}}


def test_only_empty_columns_are_filled_and_nothing_else_is_touched():
    row = _row()
    d = plan.plan_fill(row, {"Mobile_No": "9876543210", "Aadhar_No": "234567890123", "PAN_No": "ABCDE1234F",
                             "occupation": "Student", "Nationality": "Indian", "Father_Name": "Suresh",
                             "Name_of_Accused": "Somebody Else", "Cr_No": "1/2020"})
    assert d["fills"] == {"Mobile_No": "9876543210", "Aadhar_No": "234567890123", "PAN_No": "ABCDE1234F"}  # '', None, 'nan' are empty
    assert d["conflicts"] == {"occupation": ("Driver", "Student")}  # a person decides; never overwritten
    assert "Name_of_Accused" not in d["fills"] and "Cr_No" not in d["fills"]  # key columns are never planned


def test_excel_damaged_values_are_reported_not_overwritten():
    d = plan.plan_fill(_row(Mobile_No="9.87654E+11"), {"Mobile_No": "9876543210"})
    assert d["fills"] == {} and d["damaged"] == ["Mobile_No"]


def test_columns_the_table_does_not_have_yet_are_reported():
    d = plan.plan_fill(_row(), {"Facts_of_the_Case": "text", "Date_of_Report": "2025-09-17"}, existing_columns=list(_row()))
    assert set(d["needs_column"]) == {"Facts_of_the_Case", "Date_of_Report"}


def test_passport_is_not_a_main_table_column():
    assert "Passport_No" not in plan.FILLABLE


def test_the_crime_number_alone_is_not_enough_police_station_and_accused_decide():
    rows = [_row(),
            _row(Police_Station="Jeedimetla", Name_of_Accused="Other Person"),          # same number, another station
            _row(Name_of_Accused="Anil Reddy")]                                          # same crime, another accused
    m = plan.find_matches(rows, "742/2025", "Alwal PS", "Ravi Kumar")
    assert len(m) == 1 and m[0][1]["Name_of_Accused"] == "Ravi Kumar"


def test_decisions():
    one = plan.decide(_result(Mobile_No="9876543210"), [_row()])
    assert one["action"] == "fill_existing" and one["fills"] == {"Mobile_No": "9876543210"}
    assert plan.decide(_result(Nationality="Indian"), [_row()])["action"] == "no_change"
    assert plan.decide(_result(), [])["action"] == "stage_new"        # no such row: staged for review, not written live
    twins = [_row(), _row()]                                         # two identical candidates: do not guess
    assert plan.decide(_result(Mobile_No="9876543210"), twins)["action"] == "flag_ambiguous"
    nokey = {"job_id": "j", "meta": {}, "ir54": {"ocr_values": {}}}
    assert plan.decide(nokey, [_row()])["action"] == "flag_unresolved"


def test_generated_schema_follows_the_template_and_is_additive():
    pytest.importorskip("app.ir_standard.schema")
    from app.ir_standard.schema import SECTIONS
    from ocr_batch import schema_gen

    from ocr_batch import template_cols as T

    sql = schema_gen.generate_sql()
    names = schema_gen.table_names()
    assert "Ir_54_FamilyMembers" in names and "Ir_54_SimDetails" in names and "Ir_54_OcrReports" in names

    # NOTHING in the template is left without a home: every field is held by an existing IR-54 column, a new ir_54_data column,
    # or a column of a child table
    new_main = {(sk, f.key) for _c, sk, f in T.main_columns()}
    child = {(sk, tk): {ck for _c, ck, _f in T.child_columns(sk, tk)} for (sk, tk) in T.CHILD_TABLES}
    homeless = []
    for sec in SECTIONS:
        for f in sec.fields:
            if f.key not in T.COVERED.get(sec.key, ()) and (sec.key, f.key) not in new_main and sec.key not in T.SECTION_SHORT:
                homeless.append((sec.key, f.key))
        for t in sec.tables:
            assert (sec.key, t.key) in child, (sec.key, t.key)
            assert {c.key for c in t.columns} == child[(sec.key, t.key)]
    assert homeless == []
    # a template field that IR-54 already has is NOT duplicated; the new ones are named <Section>_<Field>
    assert not any(c.startswith("Person_Father") for c, _s, _f in T.main_columns())
    assert 'ADD COLUMN IF NOT EXISTS "Physical_Hair" TEXT' in sql and 'ADD COLUMN IF NOT EXISTS "Socio_Living_Status" TEXT' in sql
    # child tables carry the 7 header columns the existing IR-54 child tables use
    assert 'CREATE TABLE IF NOT EXISTS ir_db."Ir_54_FamilyMembers"' in sql and all(f'"{h}" VARCHAR' in sql for h in T.HEADER_KEY)
    assert "dopams_app.chargesheet_ocr" in sql
    upper = "\n".join(ln for ln in sql.splitlines() if not ln.lstrip().startswith("--")).upper()   # statements only, not comments
    assert "CREATE SCHEMA" not in upper                      # no new schema: only the existing ir_db / dopams_app are used
    for forbidden in ("DROP ", "TRUNCATE", "DELETE FROM", "UPDATE "):
        assert forbidden not in upper, forbidden
