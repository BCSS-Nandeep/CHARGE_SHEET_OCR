"""The worker-side loader (``DbPersister``) and the split photograph steps of ``apply``, on a THROWAWAY PostgreSQL (see test_apply)."""

import json

import pytest

pytest.importorskip("pgserver")
psycopg2 = pytest.importorskip("psycopg2")

from ocr_batch import apply as A  # noqa: E402
from ocr_batch import fileserver  # noqa: E402
from ocr_batch import stages as S  # noqa: E402
from ocr_batch.config import load_settings  # noqa: E402
from ocr_batch.fileserver import FileServerError  # noqa: E402
from ocr_batch.persist import DbPersister, classify_db_error  # noqa: E402
from tests.batch.test_apply import _add_row, _meta, _one, _result, conn, pg  # noqa: E402,F401  (fixtures + helpers of the loader tests)

CASE = "Medchal-Alwal PS-742-2025-Ravi Kumar"


class FakeStore:
    """The write side of ObjectStore, in memory."""

    def __init__(self, fail=None):
        self.objects, self.puts, self.fail = {}, [], fail

    def put_bytes(self, key, data, content_type=None):
        self.puts.append((key, len(data), content_type))
        if self.fail:
            raise self.fail
        if key in self.objects and self.objects[key] != data:
            raise FileServerError("an object with this name already exists with different content", retryable=False, code="exists_different")
        again = key in self.objects
        self.objects[key] = data
        return {"key": key, "size": len(data), "etag": "e", "already_present": again, "confirmed": True}

    def object_url(self, key):
        return "http://minio.test:9000/files/" + key.replace(" ", "%20")


def _settings(**env):
    return load_settings({"MINIO_UPLOAD_ACCESS_KEY": "u", "MINIO_UPLOAD_SECRET_KEY": "s", "BATCH_ALLOW_DB_WRITES": "yes", **env})


def _with_photo(conn, tmp_path, name="person image.jpeg", data=b"\xff\xd8\xff photo", **kw):
    _add_row(conn, **{"District_Commissionerate": "Medchal", "Police_Station": "Alwal PS", **kw})
    (tmp_path / "images").mkdir(exist_ok=True)
    (tmp_path / "images" / name).write_bytes(data)
    res = _result(images={"dir": "images", "saved": [{"name": name, "sha256": "i1"}]})
    A.load_ir(conn, res)
    return res


# ---------------------------------------------------------------------------------------------------------------------
# apply: the photograph in three steps, MinIO as the target
# ---------------------------------------------------------------------------------------------------------------------
def test_the_target_is_minio_when_its_key_is_set_else_tomcat_else_nothing():
    mine = lambda *a: {}  # noqa: E731
    assert A.resolve_uploader(_settings(), mine) == (mine, "custom")                      # a caller's own uploader always wins
    assert A.resolve_uploader(_settings())[1] == "minio"
    assert A.resolve_uploader(_settings(MINIO_UPLOAD_ACCESS_KEY="", TOMCAT_FILE_UPLOAD_URL="http://t/u")) == (A.tomcat_upload, "tomcat")
    assert A.resolve_uploader(_settings(MINIO_UPLOAD_ACCESS_KEY="")) == (None, "")


def test_the_photograph_goes_to_minio_under_the_documents_pattern_and_is_recorded_once(conn, tmp_path):
    res = _with_photo(conn, tmp_path)
    store = FakeStore()
    out = A.store_image(conn, res, tmp_path, _settings(), uploader=A.minio_uploader(store))
    key = f"uploads/IR_54_Documents/{CASE}/photograph-{CASE}.jpeg"
    assert out["status"] == "stored" and store.puts == [(key, len(b"\xff\xd8\xff photo"), "image/jpeg")]
    assert _one(conn, 'SELECT photograph, file_path FROM ir_db."Ir_54_uploaded_documents"') == (f"photograph-{CASE}.jpeg", f"uploads/IR_54_Documents/{CASE}")
    assert _one(conn, "SELECT count(*) FROM dopams_app.dopams_uploads")[0] == 0  # photo path stays in ir_db only
    assert _one(conn, 'SELECT images->0->>\'store\', images->0->>\'file\' FROM ir_db."Ir_54_OcrReports"') == ("minio", f"photograph-{CASE}.jpeg")
    assert A.store_image(conn, res, tmp_path, _settings(), uploader=A.minio_uploader(store))["status"] == "already_stored"
    assert len(store.puts) == 1                                                            # same sha256 is not uploaded twice


def test_multiple_photographs_go_to_jsonb_not_multiple_document_rows(conn, tmp_path):
    _add_row(conn, **{"District_Commissionerate": "Medchal", "Police_Station": "Alwal PS"})
    (tmp_path / "images").mkdir()
    (tmp_path / "images" / "a.jpeg").write_bytes(b"\xff\xd8\xff a")
    (tmp_path / "images" / "b.jpeg").write_bytes(b"\xff\xd8\xff b")
    res = _result(images={"dir": "images", "saved": [{"name": "a.jpeg", "sha256": "sa"}, {"name": "b.jpeg", "sha256": "sb"}]})
    A.load_ir(conn, res)
    store = FakeStore()
    out = A.store_image(conn, res, tmp_path, _settings(), uploader=A.minio_uploader(store))
    assert out["status"] == "stored" and out["count"] == 2
    assert [p[0] for p in store.puts] == [
        f"uploads/IR_54_Documents/{CASE}/photograph-{CASE}-01.jpeg",
        f"uploads/IR_54_Documents/{CASE}/photograph-{CASE}-02.jpeg",
    ]
    # one documents row (primary photo only); all paths live on Ir_54_OcrReports.images JSONB
    assert _one(conn, 'SELECT count(*), min(photograph) FROM ir_db."Ir_54_uploaded_documents"') == (1, f"photograph-{CASE}-01.jpeg")
    assert _one(conn, 'SELECT jsonb_array_length(images), images->0->>\'file\', images->1->>\'path\' FROM ir_db."Ir_54_OcrReports"') == (
        2, f"photograph-{CASE}-01.jpeg", f"uploads/IR_54_Documents/{CASE}/photograph-{CASE}-02.jpeg")


def test_without_any_upload_target_the_photograph_step_says_so_and_changes_nothing(conn, tmp_path):
    res = _with_photo(conn, tmp_path)
    out = A.store_image(conn, res, tmp_path, load_settings({}))
    assert out["status"] == "failed" and "MINIO_UPLOAD_ACCESS_KEY" in out["detail"]
    assert _one(conn, 'SELECT count(*) FROM ir_db."Ir_54_uploaded_documents"')[0] == 0


def test_existing_document_paths_do_not_block_jsonb_path_append(conn, tmp_path):
    res = _with_photo(conn, tmp_path)
    plan = A.plan_image(conn, res, tmp_path)
    assert plan["status"] == "ready" and plan["filename"] == f"photograph-{CASE}.jpeg" and len(plan["items"]) == 1
    resp = A.upload_image(plan, _settings(), A.minio_uploader(FakeStore()))
    cur = conn.cursor()                                                                    # IR already has a photograph: keep that row, append JSONB only
    cur.execute('INSERT INTO ir_db."Ir_54_uploaded_documents" ("Cr_No","Police_Station","District_Commissionerate","Name_of_Accused",photograph,file_path) '
                "VALUES ('742/2025','Alwal PS','Medchal','Ravi Kumar','their-own.jpg','x')")
    conn.commit()
    assert A.record_image(conn, res, plan, resp, _settings())["status"] == "stored"
    assert _one(conn, 'SELECT count(*), min(photograph) FROM ir_db."Ir_54_uploaded_documents"') == (1, "their-own.jpg")
    assert _one(conn, 'SELECT images->0->>\'file\' FROM ir_db."Ir_54_OcrReports"') == (f"photograph-{CASE}.jpeg",)
    assert _one(conn, "SELECT count(*) FROM dopams_app.dopams_uploads")[0] == 0


def test_upload_errors_say_whether_trying_again_can_help(conn, tmp_path):
    res = _with_photo(conn, tmp_path)
    plan = A.plan_image(conn, res, tmp_path)
    denied = A.upload_image(plan, _settings(), A.minio_uploader(FakeStore(FileServerError("HTTP 403 AccessDenied", retryable=False, code="AccessDenied"))))
    down = A.upload_image(plan, _settings(), A.minio_uploader(FakeStore(FileServerError("HTTP 503", retryable=True, code="network"))))
    assert (denied["error"], denied["retryable"]) == ("AccessDenied", False) and (down["retryable"], "503" in down["message"]) == (True, True)
    def tomcat_down(*a):                                                                   # the legacy API raises instead of answering
        raise ConnectionRefusedError("connection refused")

    unreachable = A.upload_image(plan, _settings(), tomcat_down)
    assert (unreachable["error"], unreachable["retryable"]) == ("network", True) and "ConnectionRefusedError" in unreachable["message"]
    plan["src"].unlink()
    assert A.upload_image(plan, _settings(), A.minio_uploader(FakeStore()))["error"] == "no_file"
    assert A.plan_image(conn, res, tmp_path) == {"status": "failed", "detail": "image file missing", "retryable": False}


def test_the_kill_switch_can_come_from_the_settings_file_or_the_environment(monkeypatch):
    monkeypatch.delenv(A.ALLOW_ENV, raising=False)
    assert not A.writes_allowed(load_settings({})) and A.writes_allowed(load_settings({"BATCH_ALLOW_DB_WRITES": "yes"}))
    monkeypatch.setenv(A.ALLOW_ENV, "yes")
    assert A.writes_allowed(load_settings({}))
    monkeypatch.setenv(A.ALLOW_ENV, "true")                                                # exactly "yes", as before
    assert not A.writes_allowed(load_settings({}))


# ---------------------------------------------------------------------------------------------------------------------
# the worker-side loader
# ---------------------------------------------------------------------------------------------------------------------
@pytest.fixture()
def persister(pg):
    made = []

    def connector(_settings):
        c = psycopg2.connect(pg.get_uri())
        made.append(c)
        return c

    p = DbPersister(_settings(), "ir", connector=connector)
    p.made = made
    yield p
    p.close()


def test_the_persister_loads_a_report_once_and_reports_what_it_did(conn, persister):
    _add_row(conn)
    step = persister.persist(_result())
    assert step.status == S.DONE and step.data["action"] == "fill_existing" and step.data["filled"] > 0 and step.data["report_id"]
    again = persister.persist(_result())
    assert again.status == S.DONE and again.data["status"] == "already_loaded"
    assert len(persister.made) == 1                                                        # one connection, kept for the next file
    assert _one(conn, 'SELECT count(*) FROM ir_db."Ir_54_OcrReports"')[0] == 1


def test_the_persister_loads_a_charge_sheet_and_skips_one_without_text(conn, pg):
    p = DbPersister(_settings(), "cs", connector=lambda s: psycopg2.connect(pg.get_uri()))
    cs = {"job_id": "CS1", "meta": {"media_id": "CS1", "crime_id": "C1", "charge_sheet_id": "S1", "cctns_fir_num": "742/2025", "cctns_ps_name": "Alwal"},
          "source": {"sha256": "cs-sha"}, "processing": {"pipeline": "charge_sheet_ocr", "pages": 5, "pages_ocr": 2, "status": "complete"},
          "raw": {"text": "[page 1]\nCHARGE SHEET Dist: Medak, P.S: Toopran, Year: 2019, FIR No. 121"}, "ocr": {"payload": {"fields": []}}, "validation": {}}
    assert p.persist(cs).data == {"status": "stored"} and p.persist(cs).data == {"status": "already_loaded"}
    blank = p.persist({**cs, "job_id": "CS2", "meta": {"media_id": "CS2"}, "raw": {"text": " "}, "source": {"sha256": "z"}})
    assert blank.status == S.SKIPPED and blank.data == {"status": "skipped_no_text"}
    p.close()


def test_the_photograph_stages_run_separately_and_the_record_needs_no_second_upload(conn, tmp_path, persister, monkeypatch):
    res = _with_photo(conn, tmp_path)
    store = FakeStore()
    monkeypatch.setattr(fileserver, "open_store", lambda settings, write=False: store)
    up = persister.upload_image(res, tmp_path)
    assert up.status == S.DONE and up.data["store"] == "minio" and len(store.puts) == 1 and up.data["count"] == 1
    assert _one(conn, 'SELECT count(*) FROM ir_db."Ir_54_uploaded_documents"')[0] == 0    # nothing recorded by the upload stage
    state = S.load_state(tmp_path)["image_upload"]
    assert state["resp"]["viewUrl"].startswith("uploads/IR_54_Documents/") and state["filename"] == f"photograph-{CASE}.jpeg"
    assert len(state["uploads"]) == 1
    rec = persister.record_image(res, tmp_path)                                            # a later attempt, from the saved reply only
    assert rec.status == S.DONE and len(store.puts) == 1
    assert _one(conn, 'SELECT photograph FROM ir_db."Ir_54_uploaded_documents"') == (f"photograph-{CASE}.jpeg",)
    assert persister.upload_image(res, tmp_path).status == S.SKIPPED                       # same sha already on the OCR report


def test_a_photograph_with_no_report_row_or_no_image_is_skipped_not_failed(conn, tmp_path, persister, monkeypatch):
    monkeypatch.setattr(fileserver, "open_store", lambda settings, write=False: FakeStore())
    (tmp_path / "images").mkdir()
    (tmp_path / "images" / "a.jpg").write_bytes(b"x")
    res = _result(images={"dir": "images", "saved": [{"name": "a.jpg", "sha256": "i"}]})
    persister.persist(res)                                                                 # no IR-54 row exists: the report is only staged for review
    up = persister.upload_image(res, tmp_path)
    assert up.status == S.SKIPPED and up.data == {"image": "skipped_no_ir54_row"}
    assert persister.upload_image(_result(), tmp_path).data == {"image": "no_image"}


def test_the_record_stage_without_an_upload_record_fails_clearly(conn, tmp_path, persister):
    res = _with_photo(conn, tmp_path)
    step = persister.record_image(res, tmp_path)
    assert step.status == S.FAILED and step.retryable is False and "images_upload" in step.detail


def test_a_conflicting_object_fails_clearly_even_when_documents_already_exist(conn, tmp_path, persister, monkeypatch):
    res = _with_photo(conn, tmp_path)
    store = FakeStore()
    key = f"uploads/IR_54_Documents/{CASE}/photograph-{CASE}.jpeg"
    store.objects[key] = b"another report's photograph"
    monkeypatch.setattr(fileserver, "open_store", lambda settings, write=False: store)
    failed = persister.upload_image(res, tmp_path)                                         # same name, different bytes
    assert failed.status == S.FAILED and failed.retryable is False and "different content" in failed.detail
    cur = conn.cursor()
    cur.execute('INSERT INTO ir_db."Ir_54_uploaded_documents" ("Cr_No","Police_Station","District_Commissionerate","Name_of_Accused",photograph,file_path) '
                "VALUES ('742/2025','Alwal PS','Medchal','Ravi Kumar','other.jpg','x')")
    conn.commit()
    # existing document paths do not make this a skip: the MinIO name conflict still fails until the key is free / renamed
    assert persister.upload_image(res, tmp_path).status == S.FAILED


# ---------------------------------------------------------------------------------------------------------------------
# failures
# ---------------------------------------------------------------------------------------------------------------------
def test_database_errors_are_classified_without_leaking_values():
    class Diag:
        message_primary = 'duplicate key value violates unique constraint "x"'
        message_detail = "Key (name)=(Ravi Kumar) already exists."

    class DbErr(Exception):
        pgcode, diag = "23505", Diag()

    retryable, msg = classify_db_error(DbErr("DETAIL: Key (name)=(Ravi Kumar)"))
    assert retryable is False and "23505" in msg and "Ravi" not in msg
    assert classify_db_error(psycopg2.OperationalError("connection refused"))[0] is True
    assert classify_db_error(psycopg2.InterfaceError("connection already closed"))[0] is True
    deadlock = type("Deadlock", (Exception,), {"pgcode": "40P01", "diag": None})()
    assert classify_db_error(deadlock)[0] is True and classify_db_error(ValueError("bug"))[0] is False


def test_a_missing_table_is_a_clear_final_failure_and_a_dropped_connection_is_retryable_and_replaced(conn, persister):
    _add_row(conn)
    cur = conn.cursor()
    cur.execute('DROP TABLE ir_db."Ir_54_OcrReports" CASCADE')
    conn.commit()
    step = persister.persist(_result())
    assert step.status == S.FAILED and step.retryable is False and "UndefinedTable" in step.detail and "Ir_54_OcrReports" in step.detail
    assert persister._conn is None                                                         # the connection is dropped after any error

    class Dead:
        closed = 0

        def cursor(self):
            raise psycopg2.OperationalError("server closed the connection unexpectedly")

        def rollback(self):
            raise psycopg2.InterfaceError("already closed")

        def close(self):
            pass

    broken = DbPersister(_settings(), "ir", connector=lambda s: Dead())
    out = broken.persist(_result())
    assert out.status == S.FAILED and out.retryable is True and "OperationalError" in out.detail and broken._conn is None


def test_the_persister_refuses_to_write_when_the_guards_are_not_met(monkeypatch):
    monkeypatch.delenv(A.ALLOW_ENV, raising=False)
    p = DbPersister(load_settings({"BATCH_PG_HOST": "h", "BATCH_PG_USER": "u", "BATCH_PG_PASSWORD": "p"}), "ir")      # the real guard path
    step = p.persist(_result())
    assert step.status == S.FAILED and step.retryable is False and "database writes are off" in step.detail
    other = DbPersister(load_settings({"BATCH_ALLOW_DB_WRITES": "yes", "BATCH_PG_HOST": "h", "BATCH_PG_USER": "u", "BATCH_PG_PASSWORD": "p",
                                       "BATCH_PG_DATABASE": "some_other_db"}), "ir")
    assert "works on 'dopams_cctns_v2' only" in other.persist(_result()).detail
