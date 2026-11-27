"""Command line, status / report output and the process-wide MinIO client cache."""

import json

import pytest

from ocr_batch import __main__ as cli
from ocr_batch import fileserver, runner
from ocr_batch import stages as S
from ocr_batch.config import load_settings
from ocr_batch.jobs import JobStore


@pytest.fixture()
def queue(tmp_path, monkeypatch):
    monkeypatch.setenv("BATCH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("BATCH_OUTPUT_DIR", str(tmp_path / "out"))
    return JobStore(tmp_path / "data" / "jobs.db")


def _failed(store, job_id, kind, stage):
    store.add_many([{"job_id": job_id, "kind": kind, "source_path": "k"}])
    store.claim(kind, "w", 3)
    store.set_stage(job_id, "fetch", S.DONE)
    store.set_stage(job_id, "ocr", S.DONE)
    store.set_stage(job_id, stage, S.FAILED, "reason")
    store.finish(job_id, "failed", error=f"{stage}: reason")


def test_retry_failed_can_name_the_stage_and_only_that_stage_runs_again(queue, capsys):
    _failed(queue, "a", "ir", "ocr_persist")
    _failed(queue, "b", "ir", "images_upload")
    assert cli.main(["retry-failed", "--stage", "ocr_persist"]) == 0
    assert json.loads(capsys.readouterr().out) == {"requeued": 1}
    assert queue.get("a")["status"] == "pending" and queue.get("b")["status"] == "failed"
    assert cli.main(["retry-failed", "--kind", "cs"]) == 0 and json.loads(capsys.readouterr().out) == {"requeued": 0}
    assert cli.main(["retry-failed"]) == 0 and json.loads(capsys.readouterr().out) == {"requeued": 1}   # everything still failed, as before


def test_retry_failed_include_pending_needs_a_stage_and_unknown_stages_are_refused(queue, capsys):
    assert cli.main(["retry-failed", "--include-pending"]) == 2 and "needs --stage" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.main(["retry-failed", "--stage", "nonsense"])


def test_status_and_report_show_which_stage_the_failures_are_in(queue):
    _failed(queue, "a", "ir", "ocr_persist")
    _failed(queue, "b", "ir", "ocr_persist")
    _failed(queue, "c", "cs", "ocr_persist")
    queue.update_fields("a", persist_json=json.dumps({"action": "fill_existing", "image": "stored"}))
    queue.update_fields("b", persist_json=json.dumps({"status": "already_loaded", "image": "no_image"}))
    assert "failed stages: ocr_persist=3" in runner.status_line(queue)
    rep = runner.report(queue)
    assert rep["stages"]["ir"]["ocr_persist"] == {"failed": 2} and rep["stages"]["cs"]["ocr_persist"] == {"failed": 1}
    assert "images_upload" not in rep["stages"]["cs"]
    assert rep["loaded_into_database"] == {"fill_existing": 1, "already_loaded": 1} and rep["photographs"] == {"stored": 1, "no_image": 1}


def test_a_quiet_queue_has_no_failed_stage_text(queue):
    assert runner.status_line(queue) == ""
    queue.add_many([{"job_id": "x", "kind": "ir", "source_path": "k"}])
    assert "failed stages" not in runner.status_line(queue)


def test_one_client_is_shared_per_settings_and_side(tmp_path):
    s = load_settings({"BATCH_DATA_DIR": str(tmp_path), "FILE_SERVER_ACCESS_KEY": "a", "FILE_SERVER_SECRET_KEY": "b"})
    assert fileserver.open_store(s) is fileserver.open_store(s)                      # (a boto3 client is not rebuilt for every file)
    assert fileserver.open_store(s, True) is not fileserver.open_store(s)
    assert fileserver.open_store(s, True).write and not fileserver.open_store(s).write
    other = load_settings({"BATCH_DATA_DIR": str(tmp_path), "FILE_SERVER_ACCESS_KEY": "other", "FILE_SERVER_SECRET_KEY": "b"})
    assert fileserver.open_store(other) is not fileserver.open_store(s)
