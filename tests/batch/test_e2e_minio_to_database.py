"""End to end on throwaway services: S3 emulator (moto) + embedded PostgreSQL (pgserver). Synthetic data only.

manifest (the real SQL) -> worker: GetObject into memory -> the real IR reader and photograph extractor -> load_ir into the
IR-54 tables -> PutObject of the photograph under uploads/ + HEAD -> the IR-54 documents row and the profile row.
Skipped where pgserver / moto / boto3 are not installed. Never touches a real database or object store."""

import io
import json
import socket
from pathlib import Path

import pytest

pgserver = pytest.importorskip("pgserver")
psycopg2 = pytest.importorskip("psycopg2")
boto3 = pytest.importorskip("boto3")
moto_server = pytest.importorskip("moto.server")
docx = pytest.importorskip("docx")
pytest.importorskip("cv2")

from integrations.person_images import extractor  # noqa: E402
from ocr_batch import fileserver, ir_worker, manifest  # noqa: E402
from ocr_batch import stages as S  # noqa: E402
from ocr_batch.common import Outcome, run_worker  # noqa: E402
from ocr_batch.config import load_settings  # noqa: E402
from ocr_batch.jobs import JobStore  # noqa: E402
from ocr_batch.persist import DbPersister  # noqa: E402
from tests.person_images.helpers import RED, fake_detect, make_png  # noqa: E402

HERE = Path(__file__).resolve().parent
SCHEMA_SQL = HERE.parent.parent / "ocr_batch" / "sql" / "ir54_template_schema.sql"
IR_KEY = "interrogations/interrogationreport/r1"
CS_KEY = "chargesheets/c1.pdf"
CASE = "Medchal-Alwal-742-2025-Ravi Kumar"

SOURCE_TABLES = """
CREATE SCHEMA IF NOT EXISTS be_read;
CREATE TABLE public.media_unified (media_id text PRIMARY KEY, attachment_category text, parent_entity_id text, parent_entity_type text,
  resolved_relative_path text, source_local_path text, availability_status text);
CREATE TABLE public.interrogation_unified (interrogation_report_id text, crime_id text, person_id text);
CREATE TABLE be_read.crime (crime_id text, fir_num text, ps_name text, district_name text);
CREATE TABLE public.crimes_unified (crime_id text, fir_num text);
CREATE TABLE public.persons_unified (person_id text, full_name text, relative_name text);
CREATE TABLE public.chargesheets_source (source_record_id text, payload jsonb);
CREATE TABLE public.chargesheets_unified (source_record_id text, crime_id text, chargesheet_no text, court_name text, court_case_num text, source_module text);

INSERT INTO be_read.crime VALUES ('C1', '742/2025', 'Alwal', 'Medchal');
INSERT INTO public.persons_unified VALUES ('P1', 'Ravi Kumar', 'Suresh');
INSERT INTO public.interrogation_unified VALUES ('R1', 'C1', 'P1'), ('R2', 'C1', 'P1'), ('R3', 'C1', 'P1'), ('R4', 'C1', 'P1');
INSERT INTO public.media_unified VALUES
  ('M1', 'interrogation/INTERROGATION_REPORT', 'R1', 'interrogation', 'interrogations/interrogationreport/r1', NULL, 'VERIFIED_ACCESSIBLE'),
  ('M2', 'interrogation/INTERROGATION_REPORT', 'R2', 'interrogation', NULL, '/mnt/nfs/only-on-disk.pdf', 'VERIFIED_ACCESSIBLE'),
  ('M3', 'interrogation/INTERROGATION_REPORT', 'R3', 'interrogation', 'C:\\media\\a.pdf', NULL, 'VERIFIED_ACCESSIBLE'),
  ('M5', 'interrogation/INTERROGATION_REPORT', 'R4', 'interrogation', 'interrogations/interrogationreport/r4', NULL, 'MISSING'),
  ('MC', 'chargesheets/uploadChargeSheet', 'CS1', 'chargesheet', 'chargesheets/c1.pdf', NULL, 'VERIFIED_ACCESSIBLE');
INSERT INTO public.chargesheets_source VALUES ('SR1', '{"charge_sheet_id": "CS1"}');
INSERT INTO public.chargesheets_unified VALUES ('SR1', 'C1', 'CS-9', 'Court', 'CC-1', 'cctns');
"""


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _report_docx(photo: bytes) -> bytes:
    d = docx.Document()
    d.add_paragraph("1. INDIVIDUAL PARTICULARS")
    t = d.add_table(rows=3, cols=3)
    for r, row in enumerate([["1.", "First name", "Ravi Kumar"], ["2.", "Father", "Suresh"], ["3.", "Age", "30"]]):
        for c, text in enumerate(row):
            t.cell(r, c).text = text
    d.add_paragraph("16. ARREST PARTICULARS")
    t = d.add_table(rows=3, cols=3)
    for r, row in enumerate([["", "Crime No. & Sec of law", "742/2025"], ["", "Police Station", "Alwal"], ["", "Dist/Unit", "Medchal"]]):
        for c, text in enumerate(row):
            t.cell(r, c).text = text
    d.add_picture(io.BytesIO(photo), width=docx.shared.Cm(3))
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


@pytest.fixture(scope="module")
def pg(tmp_path_factory):
    srv = pgserver.get_server(tmp_path_factory.mktemp("pg"), cleanup_mode="delete")
    yield srv
    srv.cleanup()


@pytest.fixture()
def db(pg):
    c = psycopg2.connect(pg.get_uri())
    c.autocommit = True
    cur = c.cursor()
    cur.execute("DROP SCHEMA IF EXISTS ir_db CASCADE; DROP SCHEMA IF EXISTS dopams_app CASCADE; DROP SCHEMA IF EXISTS be_read CASCADE; "
                "DROP TABLE IF EXISTS public.media_unified, public.interrogation_unified, public.crimes_unified, public.persons_unified, "
                "public.chargesheets_source, public.chargesheets_unified CASCADE;")
    cur.execute((HERE / "sql" / "live_replica.sql").read_text(encoding="utf-8"))
    cur.execute(SCHEMA_SQL.read_text(encoding="utf-8"))
    cur.execute(SOURCE_TABLES)
    cur.execute('INSERT INTO ir_db.ir_54_data ("IR_of_Accused","District_Commissionerate","Police_Station","Cr_No","Name_of_Accused") '
                "VALUES ('Ravi Kumar','Medchal','Alwal','742/2025','Ravi Kumar')")
    c.autocommit = False
    yield c
    c.close()


@pytest.fixture(scope="module")
def s3():
    server = moto_server.ThreadedMotoServer(ip_address="127.0.0.1", port=_free_port(), verbose=False)
    server.start()
    host, port = server.get_host_and_port()
    client = boto3.client("s3", endpoint_url=f"http://{host}:{port}", aws_access_key_id="x", aws_secret_access_key="y", region_name="us-east-1")
    client.create_bucket(Bucket="files")
    yield client, f"http://{host}:{port}"
    server.stop()


@pytest.fixture()
def lab(tmp_path, s3, pg, db, monkeypatch):
    client, endpoint = s3
    for obj in client.list_objects_v2(Bucket="files").get("Contents", []):
        client.delete_object(Bucket="files", Key=obj["Key"])
    photo = make_png(RED, seed=7)
    client.put_object(Bucket="files", Key=IR_KEY, Body=_report_docx(photo))
    client.put_object(Bucket="files", Key=CS_KEY, Body=b"%PDF-1.4 charge sheet bytes")
    monkeypatch.setattr(extractor, "detect_faces", fake_detect)             # the face decision; everything else in extraction is real

    def settings(name="a"):
        return load_settings({
            "BATCH_DATA_DIR": str(tmp_path / name / "data"), "BATCH_OUTPUT_DIR": str(tmp_path / name / "out"), "BATCH_MAX_ATTEMPTS": "3",
            "FILE_SERVER_BASE_URL": f"{endpoint}/files/", "FILE_SERVER_ACCESS_KEY": "read", "FILE_SERVER_SECRET_KEY": "read-secret",
            "MINIO_UPLOAD_ACCESS_KEY": "up", "MINIO_UPLOAD_SECRET_KEY": "up-secret",
            "BATCH_AUTO_PERSIST": "yes", "BATCH_ALLOW_DB_WRITES": "yes"})

    class Lab:
        pass

    lab = Lab()
    lab.s3, lab.endpoint, lab.photo, lab.settings, lab.uri, lab.db = client, endpoint, photo, settings, pg.get_uri(), db
    lab.connector = lambda _s: psycopg2.connect(pg.get_uri())
    return lab


def _one(conn, sql, args=()):
    cur = conn.cursor()
    cur.execute(sql, args)
    return cur.fetchone()


def _queue(lab, name="a"):
    settings = lab.settings(name)
    store = JobStore(settings.jobs_db)
    reader = psycopg2.connect(lab.uri)
    logs = []
    try:
        added = manifest.build(settings, store, conn=reader, log=logs.append)
    finally:
        reader.close()
    return settings, store, added, logs


def _run(settings, kind, process_fn, lab, extract=None, limit=None):
    persister = DbPersister(settings, kind, connector=lab.connector)
    return run_worker(kind, f"{kind}-e2e", process_fn, settings, once=True, limit=limit, log=lambda m: None, extract_images_fn=extract,
                      persister=persister, object_store=fileserver.ObjectStore(settings))


def test_the_manifest_queues_only_real_object_keys_that_are_not_stored_yet(lab):
    settings, store, added, logs = _queue(lab)
    assert added == {"ir": 1, "cs": 1}                                       # M2 (disk path only), M3 (disk path as key), M5 (not accessible): not queued
    assert store.get("M1")["source_path"] == IR_KEY and store.get("MC")["source_path"] == CS_KEY and store.get("M2") is None
    assert any("not a MinIO object key" in m for m in logs)
    assert not any("cannot be read" in m for m in logs)
    meta = json.loads(store.get("M1")["meta_json"])
    assert (meta["cctns_fir_num"], meta["cctns_ps_name"], meta["cctns_person_name"], meta["person_id"]) == ("742/2025", "Alwal", "Ravi Kumar", "P1")


def test_without_the_destination_tables_the_manifest_still_works_and_says_so(lab):
    cur = lab.db.cursor()
    cur.execute('DROP TABLE ir_db."Ir_54_OcrReports" CASCADE; DROP TABLE dopams_app.chargesheet_ocr CASCADE')
    lab.db.commit()
    _settings, _store, added, logs = _queue(lab, "nodest")
    assert added == {"ir": 1, "cs": 1}
    assert sum("cannot be read" in m for m in logs) == 2                        # one note per destination table


def test_a_word_report_goes_from_minio_to_the_database_and_its_photograph_back_to_minio(lab):
    settings, store, _added, _logs = _queue(lab)
    _run(settings, "ir", ir_worker.process_ir, lab, extract=ir_worker.extract_images_ir)
    row = store.get("M1")
    assert row["status"] == "done", (row["error"], row["stage_errors_json"])
    assert S.states_of(row) == {s: "done" for s in S.STAGES}
    # nothing of the original on disk: only results and the extracted photograph
    files = [p.name for p in settings.output_dir.rglob("*") if p.is_file()]
    assert sorted(files) == ["person image.png", "result.json", "stage_state.json"] and not list(settings.data_dir.rglob("*.docx"))
    assert not [p for p in (settings.work_dir).rglob("*") if p.is_file()]

    assert _one(lab.db, 'SELECT ir54_action, crime_id, person_id FROM ir_db."Ir_54_OcrReports"') == ("fill_existing", "C1", "P1")
    assert _one(lab.db, 'SELECT "Father_Name" FROM ir_db.ir_54_data')[0] == "Suresh"                      # an empty column was filled from the report
    key = f"uploads/IR_54_Documents/{CASE}/photograph-{CASE}.png"
    stored = lab.s3.get_object(Bucket="files", Key=key)["Body"].read()
    assert stored == lab.photo and lab.s3.head_object(Bucket="files", Key=key)["ContentType"] == "image/png"   # the photograph is in MinIO
    assert _one(lab.db, 'SELECT photograph, file_path FROM ir_db."Ir_54_uploaded_documents"') == (f"photograph-{CASE}.png", f"uploads/IR_54_Documents/{CASE}")
    entity, eid, view, url = _one(lab.db, "SELECT entity_type, entity_id, file_path, file_url FROM dopams_app.dopams_uploads")
    assert (entity, eid, view) == ("person", "P1", key) and "photograph" in view
    assert url == f"{lab.endpoint}/files/uploads/IR_54_Documents/Medchal-Alwal-742-2025-Ravi%20Kumar/photograph-Medchal-Alwal-742-2025-Ravi%20Kumar.png"
    images = _one(lab.db, 'SELECT images FROM ir_db."Ir_54_OcrReports"')[0]
    assert images[0]["store"] == "minio" and images[0]["file"] == f"photograph-{CASE}.png" and images[0]["dopams_upload_id"]
    assert json.loads(row["persist_json"])["action"] == "fill_existing" and json.loads(row["persist_json"])["image"] == "stored"


def test_a_charge_sheet_goes_from_minio_to_the_database(lab):
    settings, store, _added, _logs = _queue(lab)

    def fake_cs_ocr(ctx):                  # the real charge-sheet OCR runs in its own interpreter (see test_memdoc); this is its output shape
        assert ctx.data == b"%PDF-1.4 charge sheet bytes" and ctx.doc.suffix == ".pdf"
        return Outcome("done", {"meta": ctx.meta, "processing": {"pipeline": "charge_sheet_ocr", "status": "complete", "pages": 1, "pages_ocr": 0},
                                "raw": {"text": "[page 1]\nCHARGE SHEET Dist: Medchal, P.S: Alwal, FIR No. 742"},
                                "ocr": {"payload": {"fields": [{"label": "District", "value": "Medchal"}]}},
                                "validation": {"cctns_values_found_in_text": {"fir_num": True}}}, pages=1, summary={"status": "complete"})

    _run(settings, "cs", fake_cs_ocr, lab)
    row = store.get("MC")
    assert row["status"] == "done", (row["error"], row["stage_errors_json"])
    assert _one(lab.db, "SELECT media_id, cr_no, police_station, pages, status FROM dopams_app.chargesheet_ocr") == ("MC", "742/2025", "Alwal", 1, "complete")


def test_what_is_stored_is_left_out_of_the_next_manifest_and_never_stored_twice(lab):
    settings, store, _added, _logs = _queue(lab)
    _run(settings, "ir", ir_worker.process_ir, lab, extract=ir_worker.extract_images_ir)
    assert store.get("M1")["status"] == "done"
    # a brand-new queue: the report is now in Ir_54_OcrReports, so the manifest does not list it again (NOT EXISTS), the charge sheet still is
    _s2, store2, added2, _ = _queue(lab, "second")
    assert added2 == {"ir": 0, "cs": 1} and store2.get("M1") is None
    # even forced through the pipeline a second time, nothing is stored twice (media id / sha guards, photograph already recorded)
    s3_settings = lab.settings("third")
    store3 = JobStore(s3_settings.jobs_db)
    store3.add_many([{"job_id": "M1", "kind": "ir", "source_path": IR_KEY, "meta": {"media_id": "M1", "cctns_fir_num": "742/2025", "cctns_ps_name": "Alwal",
                                                                                      "cctns_district": "Medchal", "cctns_person_name": "Ravi Kumar", "crime_id": "C1",
                                                                                      "person_id": "P1", "report_id": "R1"}}])
    before = lab.s3.list_objects_v2(Bucket="files")["KeyCount"]
    _run(s3_settings, "ir", ir_worker.process_ir, lab, extract=ir_worker.extract_images_ir)
    row = store3.get("M1")
    assert row["status"] == "done" and (row["images_upload_status"], row["images_db_status"]) == ("skipped", "skipped")
    assert _one(lab.db, 'SELECT count(*) FROM ir_db."Ir_54_OcrReports"')[0] == 1
    assert _one(lab.db, 'SELECT count(*) FROM ir_db."Ir_54_uploaded_documents"')[0] == 1
    assert _one(lab.db, "SELECT count(*) FROM dopams_app.dopams_uploads")[0] == 1
    assert lab.s3.list_objects_v2(Bucket="files")["KeyCount"] == before


def test_a_database_that_is_down_costs_only_the_loading_step(lab):
    settings, store, _added, _logs = _queue(lab)
    up = {"on": False}

    def connector(s):
        if not up["on"]:
            raise psycopg2.OperationalError("could not connect to server")
        return psycopg2.connect(lab.uri)

    persister = DbPersister(settings, "ir", connector=connector)
    reads = []
    real = fileserver.ObjectStore(settings)
    original_get = real.get_bytes
    real.get_bytes = lambda key, mx: reads.append(key) or original_get(key, mx)

    def go():
        run_worker("ir", "ir-e2e", ir_worker.process_ir, settings, once=True, limit=1, log=lambda m: None,
                   extract_images_fn=ir_worker.extract_images_ir, persister=persister, object_store=real)

    go()
    row = store.get("M1")
    assert row["status"] == "pending" and S.states_of(row)["ocr_persist"] == "failed" and "OperationalError" in row["stage_errors_json"]
    assert S.states_of(row)["ocr"] == "done" and S.states_of(row)["images_extract"] == "done"
    assert _one(lab.db, 'SELECT count(*) FROM ir_db."Ir_54_OcrReports"')[0] == 0
    up["on"] = True                                                                          # the database is back
    go()
    row = store.get("M1")
    assert row["status"] == "done" and S.states_of(row) == {s: "done" for s in S.STAGES}
    assert reads == [IR_KEY]                                                                 # the original was fetched ONCE, OCR ran once
    assert _one(lab.db, 'SELECT count(*) FROM ir_db."Ir_54_OcrReports"')[0] == 1
