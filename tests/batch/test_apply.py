"""The loader against a THROWAWAY PostgreSQL (embedded, structure-only copies of the live IR-54 tables). Synthetic data only.
Skipped automatically where the `pgserver` package is not installed. Never touches a real database."""

import json
from pathlib import Path

import pytest

pgserver = pytest.importorskip("pgserver")
psycopg2 = pytest.importorskip("psycopg2")

from ocr_batch import apply as A  # noqa: E402
from ocr_batch import irmap, validate as V  # noqa: E402
from ocr_batch.config import load_settings  # noqa: E402

HERE = Path(__file__).resolve().parent
SCHEMA_SQL = HERE.parent.parent / "ocr_batch" / "sql" / "ir54_template_schema.sql"


@pytest.fixture(scope="module")
def pg(tmp_path_factory):
    srv = pgserver.get_server(tmp_path_factory.mktemp("pg"), cleanup_mode="delete")
    yield srv
    srv.cleanup()


@pytest.fixture()
def conn(pg):
    c = psycopg2.connect(pg.get_uri())
    c.autocommit = True
    cur = c.cursor()
    cur.execute("DROP SCHEMA IF EXISTS ir_db CASCADE; DROP SCHEMA IF EXISTS dopams_app CASCADE;")
    cur.execute((HERE / "sql" / "live_replica.sql").read_text(encoding="utf-8"))
    cur.execute(SCHEMA_SQL.read_text(encoding="utf-8"))
    c.autocommit = False
    yield c
    c.close()


def _aadhaar():
    return next("23456789012" + d for d in "0123456789" if V.aadhaar_valid("23456789012" + d))


def _std():
    return {"sections": {
        "s00_narrative": {"report_date": "17.09.2025", "officer": "Sub Inspector", "part1_facts": "Facts of the case ..."},
        "s01_individual_particulars": {"name_first": "Ravi Kumar", "father_name": "Suresh", "age": "30", "nationality": "India",
                                       "present_address": "H.No 1 Alwal", "religion": "Hindu", "category": {"selected": "BC", "other": None}},
        "s02_unique_identifiers": {"mobile_number": "9876543210", "aadhaar_number": _aadhaar(), "social_media_account": "insta_ravi",
                                   "email_ids": "ravi@example.org"},
        "s03_physical_features": {"hair": {"selected": "Black", "other": None}, "identification_marks": "mole on neck"},
        "s05_family_history": {"family_stay_together": {"selected": "Yes", "other": None},
                               "members": [{"relation": "Father", "name": "Suresh", "address": "Alwal", "alive_dead": {"selected": "Alive", "other": None}},
                                           {"relation": "Mother", "name": None}]},
        "s16_arrest_particulars": {"crime_no_section": "742/2025 U/s 8(c) NDPS Act", "police_station": "Arresting PS"},
        "s17_previous_cases": {"cases": [{"cr_no": "10/2020", "ps": "Alwal", "section_of_law": "20(b)", "dist_unit_division": "Cyb", "remarks": "closed"}]},
    }}


def _meta(**kw):
    m = {"media_id": "M1", "report_id": "R1", "crime_id": "C1", "person_id": "P1", "cctns_fir_num": "742/2025",
         "cctns_ps_name": "Alwal", "cctns_district": "Medchal", "cctns_person_name": "Ravi Kumar"}
    m.update(kw)
    return m


def _result(meta=None, std=None, sha="sha-1", images=None):
    meta, std = meta or _meta(), std or _std()
    return {"job_id": meta["media_id"], "meta": meta, "source": {"sha256": sha}, "processing": {"pipeline": "ir_rules_docx", "pages": None},
            "raw": {"text": "raw report text"}, "standard_ir": std, "ir54": irmap.to_ir54(std, meta),
            "validation": {"confidence": "high", "checks": {"cr_no": {"status": "match"}}, "review_flags": []},
            "images": images or {"dir": "images", "saved": []}}


def _add_row(conn, **cols):
    base = {"IR_of_Accused": "Ravi Kumar", "District_Commissionerate": "Medchal", "Police_Station": "Alwal", "Cr_No": "742/2025",
            "Name_of_Accused": "Ravi Kumar"}
    base.update(cols)
    cur = conn.cursor()
    names = ", ".join(f'"{c}"' for c in base)
    cur.execute(f"INSERT INTO ir_db.ir_54_data ({names}) VALUES ({', '.join(['%s'] * len(base))})", list(base.values()))
    conn.commit()


def _one(conn, sql, args=()):
    cur = conn.cursor()
    cur.execute(sql, args)
    return cur.fetchone()


def test_wrong_document_type_gate_records_a_report_but_never_fills_ir54(conn):
    """A non-IR form tagged as interrogation report must not write accused fields; it only leaves a gated report row
    so the same media_id is not re-queued as waiting."""
    _add_row(conn, **{"Mobile_No": "", "Father_Name": ""})
    res = _result()
    res["processing"]["gate"] = "wrong_document_type"
    res["validation"]["review_flags"] = ["wrong_document_type"]
    res["validation"]["confidence"] = "high"  # even if a cross-check looked good, the gate wins
    out = A.load_ir(conn, res)
    assert out["status"] == "loaded" and out["action"] == "rejected_wrong_document_type"
    assert out["filled_columns"] == []
    mobile, father = _one(conn, 'SELECT "Mobile_No","Father_Name" FROM ir_db.ir_54_data')
    assert mobile in (None, "") and father in (None, "")  # untouched placeholders
    assert _one(conn, 'SELECT count(*) FROM ir_db."Ir_54_OcrFillAudit"')[0] == 0
    assert _one(conn, 'SELECT count(*) FROM ir_db."Ir_54_FamilyMembers"')[0] == 0
    assert _one(conn, 'SELECT ir54_action, confidence FROM ir_db."Ir_54_OcrReports"') == ("rejected_wrong_document_type", "low")
    # and the media is no longer "waiting"
    assert A.load_ir(conn, res)["status"] == "already_loaded"


def test_existing_row_is_filled_only_where_empty_and_nothing_else_changes(conn):
    _add_row(conn, **{"Father_Name": "Suresh", "Mobile_No": "", "Aadhar_No": "nan", "DOB_Age": "45", "Nationality": "Indian"})
    out = A.load_ir(conn, _result())
    assert out["status"] == "loaded" and out["action"] == "fill_existing"
    row = _one(conn, 'SELECT "Mobile_No","Aadhar_No","DOB_Age","Nationality","Present_Address" FROM ir_db.ir_54_data')
    assert row == ("9876543210", _aadhaar(), "45", "Indian", "H.No 1 Alwal")   # placeholders filled; the typed age (45) is NOT replaced by 30
    assert _one(conn, 'SELECT "Person_Religion","Person_Category","Physical_Hair","Family_Stay_Together","Id_Email_Ids" FROM ir_db.ir_54_data') == \
        ("Hindu", "BC", "Black", "Yes", "ravi@example.org")                       # template columns filled from the template
    assert _one(conn, 'SELECT "Facts_of_the_Case" FROM ir_db.ir_54_data')[0] == "Facts of the case ..."
    assert str(_one(conn, 'SELECT "Date_of_Report" FROM ir_db.ir_54_data')[0]) == "2025-09-17"
    assert _one(conn, "SELECT crime_id, person_id FROM ir_db.ir_54_data") == ("C1", "P1")
    cur = conn.cursor()
    cur.execute('SELECT column_name, old_value, new_value FROM ir_db."Ir_54_OcrFillAudit" WHERE column_name = \'Aadhar_No\'')
    assert cur.fetchall() == [("Aadhar_No", "nan", _aadhaar())]                   # every fill is logged with the old value
    assert _one(conn, 'SELECT count(*) FROM ir_db.ir_54_data')[0] == 1          # no row added
    assert _one(conn, 'SELECT ir54_action, confidence FROM ir_db."Ir_54_OcrReports"') == ("fill_existing", "high")


def test_the_same_file_is_never_loaded_twice(conn):
    _add_row(conn)
    assert A.load_ir(conn, _result())["status"] == "loaded"
    snapshot = _one(conn, 'SELECT count(*) FROM ir_db."Ir_54_OcrFillAudit"')[0]
    assert A.load_ir(conn, _result())["status"] == "already_loaded"                      # same media id
    assert A.load_ir(conn, _result(meta=_meta(media_id="M2")))["status"] == "already_loaded"  # same bytes under another id
    assert _one(conn, 'SELECT count(*) FROM ir_db."Ir_54_OcrFillAudit"')[0] == snapshot
    assert _one(conn, 'SELECT count(*) FROM ir_db."Ir_54_OcrReports"')[0] == 1


def test_child_rows_are_added_once_and_never_on_top_of_existing_ones(conn):
    _add_row(conn)
    A.load_ir(conn, _result())
    assert _one(conn, 'SELECT count(*), min("Previous_Cr_No"), min("Remarks") FROM ir_db."Ir_54_PreviousCases"') == (1, "10/2020", "closed")
    assert _one(conn, 'SELECT count(*), min("Name"), min("Relation") FROM ir_db."Ir_54_FamilyMembers"') == (1, "Suresh", "Father")  # the empty Mother row is not a row
    assert _one(conn, 'SELECT "Social_Media_Accounts" FROM ir_db."Ir_54_socialmedia"') == ("insta_ravi",)
    assert _one(conn, 'SELECT created_by FROM ir_db."Ir_54_FamilyMembers"') == ("ocr_batch",)
    # a second IR of the same person with different data must not add to rows that exist already
    A.load_ir(conn, _result(meta=_meta(media_id="M3"), sha="sha-3"))
    assert _one(conn, 'SELECT count(*) FROM ir_db."Ir_54_PreviousCases"')[0] == 1


def test_two_equally_good_rows_are_flagged_and_nothing_is_written_to_ir54(conn):
    _add_row(conn)
    _add_row(conn)
    out = A.load_ir(conn, _result())
    assert out["action"] == "flag_ambiguous" and out["filled_columns"] == []
    assert _one(conn, 'SELECT count(*) FROM ir_db."Ir_54_OcrFillAudit"')[0] == 0
    assert _one(conn, 'SELECT count(*) FROM ir_db."Ir_54_FamilyMembers"')[0] == 0
    assert _one(conn, "SELECT count(*) FROM ir_db.ir_54_data WHERE \"Mobile_No\" IS NOT NULL")[0] == 0
    assert _one(conn, 'SELECT ir54_action FROM ir_db."Ir_54_OcrReports"') == ("flag_ambiguous",)   # kept for a person to resolve


def test_a_report_without_a_row_is_stored_for_review_and_inserted_only_when_asked(conn):
    out = A.load_ir(conn, _result())
    assert out["action"] == "stage_new"
    assert _one(conn, "SELECT count(*) FROM ir_db.ir_54_data")[0] == 0                           # nothing in the live table
    assert _one(conn, 'SELECT count(*) FROM ir_db."Ir_54_OcrReports"')[0] == 1                   # but the report is kept
    out = A.load_ir(conn, _result(meta=_meta(media_id="M9"), sha="sha-9"), insert_new=True)
    assert out["status"] == "loaded" and out["action"] == "inserted_new"
    assert _one(conn, 'SELECT "Name_of_Accused","Police_Station","Cr_No",created_by,"Mobile_No" FROM ir_db.ir_54_data') == \
        ("Ravi Kumar", "Alwal", "742/2025", "ocr_batch", "9876543210")        # key columns come from CCTNS
    assert _one(conn, 'SELECT count(*) FROM ir_db."Ir_54_FamilyMembers"')[0] == 1


def test_charge_sheet_ocr_is_one_row_per_file(conn):
    cs = {"job_id": "CS1", "meta": {"media_id": "CS1", "crime_id": "C1", "charge_sheet_id": "S1", "cctns_fir_num": "742/2025", "cctns_ps_name": "Alwal"},
          "source": {"sha256": "cs-sha"}, "processing": {"pipeline": "charge_sheet_ocr", "pages": 5, "pages_ocr": 2, "status": "complete"},
          "raw": {"text": "[page 1]\nCHARGE SHEET Dist: Medak, P.S: Toopran, Year: 2019, FIR No. 121"},
          "ocr": {"payload": {"fields": [{"label": "District", "value": "Medak"}]}}, "validation": {"cctns_values_found_in_text": {"fir_num": True}}}
    assert A.load_chargesheet(conn, cs)["status"] == "stored"
    assert A.load_chargesheet(conn, cs)["status"] == "already_loaded"
    assert _one(conn, "SELECT count(*), min(cr_no), min(pages), min(keys->>'police_station') FROM public.chargesheet_ocr") == (1, "742/2025", 5, "Toopran")
    assert A.load_chargesheet(conn, {**cs, "job_id": "CS2", "meta": {"media_id": "CS2"}, "raw": {"text": " "}})["status"] == "skipped_no_text"


def test_photograph_goes_to_the_ir54_documents_pattern_once(conn, tmp_path):
    _add_row(conn, **{"District_Commissionerate": "Medchal", "Police_Station": "Alwal PS"})
    (tmp_path / "images").mkdir()
    (tmp_path / "images" / "person image.jpeg").write_bytes(b"\xff\xd8\xff fake jpeg")
    res = _result(images={"dir": "images", "saved": [{"name": "person image.jpeg", "sha256": "img1"}]})
    A.load_ir(conn, res)
    settings = load_settings({"TOMCAT_FILE_UPLOAD_URL": "http://tomcat.local/upload", "TOMCAT_FILE_API_URL": "http://tomcat.local/api"})
    calls = []

    def fake_upload(url, folder, filename, data):
        calls.append((folder, filename, len(data)))
        return {"fileName": filename, "viewUrl": f"/files/{folder}/{filename}", "downloadUrl": "http://tomcat.local/dl"}

    out = A.store_image(conn, res, tmp_path, settings, uploader=fake_upload)
    case = "Medchal-Alwal PS-742-2025-Ravi Kumar"
    assert out["status"] == "stored" and calls == [(f"uploads/IR_54_Documents/{case}", f"photograph-{case}.jpeg", 13)]
    assert _one(conn, 'SELECT photograph, file_path FROM ir_db."Ir_54_uploaded_documents"') == (f"photograph-{case}.jpeg", f"uploads/IR_54_Documents/{case}")
    assert _one(conn, "SELECT count(*) FROM dopams_app.dopams_uploads")[0] == 0  # photo path stays in ir_db only
    # a second run skips the same sha256 already noted on the OCR report
    assert A.store_image(conn, res, tmp_path, settings, uploader=fake_upload)["status"] == "already_stored" and len(calls) == 1


def test_existing_photograph_paths_do_not_block_jsonb_append_and_failed_upload_changes_nothing(conn, tmp_path):
    _add_row(conn)
    (tmp_path / "images").mkdir()
    (tmp_path / "images" / "a.jpg").write_bytes(b"x")
    res = _result(images={"dir": "images", "saved": [{"name": "a.jpg", "sha256": "i"}]})
    A.load_ir(conn, res)
    settings = load_settings({"TOMCAT_FILE_UPLOAD_URL": "http://t/u"})
    out = A.store_image(conn, res, tmp_path, settings, uploader=lambda *a: {"error": "file already exists", "message": "exists"})
    assert out["status"] == "failed" and _one(conn, 'SELECT count(*) FROM ir_db."Ir_54_uploaded_documents"')[0] == 0
    cur = conn.cursor()
    cur.execute('INSERT INTO ir_db."Ir_54_uploaded_documents" ("Cr_No","Police_Station","District_Commissionerate","Name_of_Accused",photograph,file_path) '
                "VALUES ('742/2025','Alwal','Medchal','Ravi Kumar','their-own-photo.jpg','somewhere')")
    conn.commit()
    calls = []

    def fake_upload(url, folder, filename, data):
        calls.append(filename)
        return {"fileName": filename, "viewUrl": f"{folder}/{filename}"}

    out = A.store_image(conn, res, tmp_path, settings, uploader=fake_upload)
    assert out["status"] == "stored" and len(calls) == 1
    # documents row unchanged; new path only on Ir_54_OcrReports.images JSONB
    assert _one(conn, 'SELECT count(*), min(photograph) FROM ir_db."Ir_54_uploaded_documents"') == (1, "their-own-photo.jpg")
    assert _one(conn, 'SELECT images->0->>\'file\' FROM ir_db."Ir_54_OcrReports"')[0] == "photograph-Medchal-Alwal-742-2025-Ravi Kumar.jpg"


def test_writes_are_refused_unless_every_guard_is_satisfied(monkeypatch):
    s = load_settings({"BATCH_PG_HOST": "h", "BATCH_PG_USER": "u", "BATCH_PG_PASSWORD": "p"})
    monkeypatch.delenv(A.ALLOW_ENV, raising=False)
    with pytest.raises(A.WritesNotAllowed, match="writes are off"):
        A.connect_write(s)
    monkeypatch.setenv(A.ALLOW_ENV, "yes")
    other = load_settings({"BATCH_PG_HOST": "h", "BATCH_PG_USER": "u", "BATCH_PG_PASSWORD": "p", "BATCH_PG_DATABASE": "some_other_db"})
    with pytest.raises(A.WritesNotAllowed, match="works on 'dopams_cctns_v2' only"):
        A.connect_write(other)
