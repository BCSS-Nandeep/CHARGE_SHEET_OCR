"""Stage tracking in the job queue: independent stage statuses, the roll-up, in-place upgrade of an old queue, selective retry."""

import json
import sqlite3
import threading

import pytest

from ocr_batch import stages as S
from ocr_batch.config import load_settings
from ocr_batch.jobs import JobStore


def _settings(**env):
    return load_settings({"BATCH_AUTO_PERSIST": "yes", "BATCH_ALLOW_DB_WRITES": "yes", "MINIO_UPLOAD_ACCESS_KEY": "a",
                          "MINIO_UPLOAD_SECRET_KEY": "b", **env})


def _job(store, job_id="j", kind="ir", **stage):
    store.add_many([{"job_id": job_id, "kind": kind, "source_path": "k"}])
    row = store.claim(kind, "w", 3)
    for name, status in stage.items():
        store.set_stage(job_id, name, status, "boom" if status == S.FAILED else None)
    return row


# ---------------------------------------------------------------------------------------------------------------------
# which stages a job needs, and the roll-up
# ---------------------------------------------------------------------------------------------------------------------
def test_required_stages_follow_kind_source_and_the_two_switches():
    on, off = _settings(), load_settings({})
    assert S.required_stages("ir", off) == ("fetch", "ocr", "images_extract")                       # loading is off: OCR + photographs only
    assert S.required_stages("ir", on) == ("fetch", "ocr", "images_extract", "ocr_persist", "images_upload", "images_db")
    assert S.required_stages("cs", on) == ("fetch", "ocr", "ocr_persist")                           # charge sheets never reach the image stages
    assert S.required_stages("ir", on, "local") == ("fetch", "ocr", "images_extract")               # a local test file is never written to a database
    no_target = load_settings({"BATCH_AUTO_PERSIST": "yes", "BATCH_ALLOW_DB_WRITES": "yes"})       # nowhere to store photographs yet
    assert S.required_stages("ir", no_target) == ("fetch", "ocr", "images_extract", "ocr_persist")
    assert S.applicable("cs") == ("fetch", "ocr", "ocr_persist") and S.applicable("ir") == S.STAGES


def test_rollup_resumes_or_fails_by_what_failed_and_whether_trying_again_can_help():
    req = ("fetch", "ocr", "ocr_persist")
    ok = {"fetch": S.DONE, "ocr": S.DONE, "ocr_persist": S.DONE}
    assert S.rollup(ok, req, False, 1, 3) == "done"
    assert S.rollup({**ok, "ocr_persist": S.SKIPPED}, req, False, 1, 3) == "done"                    # a skipped stage is settled
    down = {**ok, "ocr_persist": S.FAILED}
    assert S.rollup(down, req, True, 1, 3) == "pending"                                              # retryable and attempts left
    assert S.rollup(down, req, True, 3, 3) == "failed"                                               # attempts used up
    assert S.rollup(down, req, False, 1, 3) == "failed"                                              # trying again cannot help
    assert S.rollup({**ok, "ocr_persist": S.PENDING}, req, True, 1, 3) == "failed"                   # never loop on a stage that did not run


def test_states_of_reads_empty_cells_as_pending(tmp_path):
    store = JobStore(tmp_path / "j.db")
    _job(store)
    store.set_stage("j", "fetch", S.DONE)
    assert S.states_of(store.get("j")) == {"fetch": "done", "ocr": "pending", "ocr_persist": "pending", "images_extract": "pending",
                                           "images_upload": "pending", "images_db": "pending"}
    with pytest.raises(ValueError, match="unknown stage"):
        S.column("nope")


# ---------------------------------------------------------------------------------------------------------------------
# the queue
# ---------------------------------------------------------------------------------------------------------------------
def test_each_stage_is_recorded_on_its_own_and_a_failure_keeps_its_reason(tmp_path):
    store = JobStore(tmp_path / "j.db")
    _job(store)
    store.set_stage("j", "fetch", S.DONE)
    store.set_stage("j", "ocr", S.DONE)
    store.set_stage("j", "ocr_persist", S.FAILED, "OperationalError [08006]")
    row = store.get("j")
    assert (row["fetch_status"], row["ocr_status"], row["ocr_persist_status"]) == ("done", "done", "failed")
    assert json.loads(row["stage_errors_json"]) == {"ocr_persist": "OperationalError [08006]"}
    store.set_stage("j", "ocr_persist", S.DONE)                                                       # once it works, the reason goes
    assert store.get("j")["stage_errors_json"] is None
    store.update_fields("j", persist_json=json.dumps({"action": "fill_existing"}), seconds=1.5)
    assert json.loads(store.get("j")["persist_json"]) == {"action": "fill_existing"}


def test_a_queue_made_before_the_stage_columns_is_upgraded_in_place(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript("""
        CREATE TABLE jobs (job_id TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', priority INTEGER NOT NULL DEFAULT 0,
          source_path TEXT, source_mode TEXT NOT NULL DEFAULT 'server', meta_json TEXT NOT NULL DEFAULT '{}', attempts INTEGER NOT NULL DEFAULT 0,
          worker TEXT, sha256 TEXT, size_bytes INTEGER, detected_kind TEXT, pages INTEGER, seconds REAL, summary_json TEXT, result_path TEXT,
          error TEXT, heartbeat_at REAL, started_at REAL, finished_at REAL, created_at REAL NOT NULL DEFAULT 0);
        INSERT INTO jobs(job_id, kind, status) VALUES ('ir-done','ir','done'), ('cs-done','cs','done'), ('dup','cs','duplicate'),
                                                      ('bad','ir','failed'), ('todo','ir','pending');
    """)
    old.commit()
    old.close()
    store = JobStore(path)
    JobStore(path)                                                                                     # opening it again changes nothing
    rows = {r["job_id"]: S.states_of(r) for r in (store.get(j) for j in ("ir-done", "cs-done", "dup", "bad", "todo"))}
    assert rows["ir-done"]["ocr"] == "done" and rows["ir-done"]["fetch"] == "done" and rows["ir-done"]["images_extract"] == "done"
    assert rows["cs-done"]["ocr"] == "done" and rows["cs-done"]["images_extract"] == "pending"
    assert rows["dup"]["ocr"] == "skipped"
    assert rows["bad"]["ocr"] == "pending" and rows["todo"]["fetch"] == "pending"                     # unfinished work keeps starting at the beginning
    assert store.stats() == {"ir": {"done": 1, "failed": 1, "pending": 1}, "cs": {"done": 1, "duplicate": 1}}


def test_several_processes_opening_an_old_queue_at_once_do_not_collide(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")                                                            # as every queue made by JobStore is
    con.execute("CREATE TABLE jobs (job_id TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', priority INTEGER NOT NULL DEFAULT 0,"
                " source_path TEXT, source_mode TEXT NOT NULL DEFAULT 'server', meta_json TEXT NOT NULL DEFAULT '{}', attempts INTEGER NOT NULL DEFAULT 0,"
                " worker TEXT, sha256 TEXT, size_bytes INTEGER, detected_kind TEXT, pages INTEGER, seconds REAL, summary_json TEXT, result_path TEXT,"
                " error TEXT, heartbeat_at REAL, started_at REAL, finished_at REAL, created_at REAL NOT NULL DEFAULT 0)")
    con.commit()
    con.close()
    errors = []

    def open_store():
        try:
            JobStore(path)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=open_store) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []


def test_retrying_a_failed_stage_leaves_finished_stages_alone(tmp_path):
    store = JobStore(tmp_path / "j.db")
    for jid in ("a", "b"):
        _job(store, jid)
        for st in ("fetch", "ocr", "images_extract", "ocr_persist"):
            store.set_stage(jid, st, S.DONE)
    store.set_stage("a", "images_upload", S.FAILED, "HTTP 403")
    store.set_stage("b", "images_upload", S.DONE)
    store.set_stage("b", "images_db", S.FAILED, "OperationalError")
    for jid in ("a", "b"):
        store.finish(jid, "failed", error="x")
    assert store.requeue_failed("ir", stage="images_upload") == 1                                      # only the job that failed AT that stage
    a, b = store.get("a"), store.get("b")
    assert (a["status"], a["attempts"], a["images_upload_status"], a["ocr_persist_status"]) == ("pending", 0, None, "done")
    assert (b["status"], b["images_db_status"]) == ("failed", "failed")
    assert store.requeue_failed(stage="images_db") == 1
    b = store.get("b")
    assert (b["status"], b["images_upload_status"], b["images_db_status"]) == ("pending", "done", None)   # upload was fine: it is not redone


def test_retrying_a_stage_also_redoes_what_was_derived_from_it(tmp_path):
    store = JobStore(tmp_path / "j.db")
    _job(store, "a")
    for st in ("fetch", "ocr", "images_extract", "images_db", "images_upload"):
        store.set_stage("a", st, S.DONE)
    store.set_stage("a", "images_upload", S.SKIPPED)
    store.set_stage("a", "ocr_persist", S.FAILED, "x")
    store.finish("a", "failed", error="x")
    assert store.requeue_failed(stage="ocr_persist") == 1
    a = store.get("a")
    assert (a["ocr_persist_status"], a["images_upload_status"], a["images_db_status"]) == (None, None, None)   # photographs are decided again
    assert (a["fetch_status"], a["ocr_status"], a["images_extract_status"]) == ("done", "done", "done")
    store.set_stage("a", "ocr", S.FAILED, "no usable text")
    store.finish("a", "failed", error="x")
    assert store.requeue_failed(stage="ocr") == 1                                                      # OCR again = the whole file again
    assert S.states_of(store.get("a")) == {s: "pending" for s in S.STAGES}


def test_image_stages_are_never_retried_for_charge_sheets(tmp_path):
    store = JobStore(tmp_path / "j.db")
    _job(store, "c", kind="cs")
    store.set_stage("c", "images_upload", S.FAILED, "x")
    store.finish("c", "failed", error="x")
    assert store.requeue_failed(stage="images_upload") == 0


def test_include_pending_picks_up_results_that_were_never_loaded(tmp_path):
    store = JobStore(tmp_path / "j.db")
    for jid, ocr in (("loaded", "done"), ("never", "done"), ("noocr", "pending")):
        _job(store, jid)
        store.set_stage(jid, "ocr", ocr)
        store.finish(jid, "done" if ocr == "done" else "failed")
    store.set_stage("loaded", "ocr_persist", S.DONE)
    assert store.requeue_failed(stage="ocr_persist") == 0                                              # nothing FAILED at that stage
    assert store.requeue_failed(stage="ocr_persist", include_pending=True) == 1                        # 'never': OCR done, loading never ran
    assert store.get("never")["status"] == "pending" and store.get("loaded")["status"] == "done" and store.get("noocr")["status"] == "failed"


def test_whole_job_retry_resets_only_the_failed_stages(tmp_path):
    store = JobStore(tmp_path / "j.db")
    _job(store, "a")
    store.set_stage("a", "fetch", S.DONE)
    store.set_stage("a", "ocr", S.DONE)
    store.set_stage("a", "ocr_persist", S.FAILED, "x")
    store.finish("a", "failed", error="x")
    assert store.requeue_failed() == 1
    a = store.get("a")
    assert (a["status"], a["attempts"], a["error"], a["stage_errors_json"]) == ("pending", 0, None, None)
    assert (a["fetch_status"], a["ocr_status"], a["ocr_persist_status"]) == ("done", "done", None)


def test_stage_counts_per_kind(tmp_path):
    store = JobStore(tmp_path / "j.db")
    for jid, kind in (("a", "ir"), ("b", "ir"), ("c", "cs")):
        _job(store, jid, kind)
        store.set_stage(jid, "ocr", S.DONE)
    store.set_stage("b", "ocr_persist", S.FAILED, "x")
    counts = store.stage_stats()
    assert counts["ir"]["ocr"] == {"done": 2} and counts["ir"]["ocr_persist"] == {"pending": 1, "failed": 1}
    assert "images_upload" not in counts["cs"] and counts["cs"]["ocr"] == {"done": 1}


def test_stage_state_file_survives_and_merges(tmp_path):
    S.save_state(tmp_path, "image_upload", {"resp": {"viewUrl": "uploads/a.jpg"}})
    S.save_state(tmp_path, "other", {"x": 1})
    assert S.load_state(tmp_path)["image_upload"]["resp"]["viewUrl"] == "uploads/a.jpg"
    S.save_state(tmp_path, "other", None)
    assert list(S.load_state(tmp_path)) == ["image_upload"]
    assert S.load_state(tmp_path / "missing") == {}

