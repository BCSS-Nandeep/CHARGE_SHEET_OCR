"""The automatic pipeline: fetch from MinIO into memory -> OCR -> load into the database -> photograph to MinIO -> record,
one independent stage each. The real worker loop and job queue run here; MinIO and the database are replaced by fakes."""

import hashlib
import json
from pathlib import Path

import pytest

from ocr_batch import stages as S
from ocr_batch.common import Outcome, run_worker
from ocr_batch.config import load_settings
from ocr_batch.fileserver import FileServerError
from ocr_batch.jobs import JobStore
from ocr_batch.stages import StepResult

PDF = b"%PDF-1.7 interrogation report body"
IR_KEY = "interrogations/interrogationreport/m1.pdf"


class FakeMinio:
    """Stands in for ObjectStore.get_bytes; remembers what was asked for."""

    def __init__(self, objects=None):
        self.objects = dict(objects or {IR_KEY: PDF})
        self.calls = []
        self.fail = []

    def get_bytes(self, key, max_bytes):
        self.calls.append(key)
        if self.fail:
            raise self.fail.pop(0)
        if key not in self.objects:
            raise FileServerError("HTTP 404", retryable=False)
        data = self.objects[key]
        if len(data) > max_bytes:
            raise FileServerError("file larger than 60 MB", retryable=False)
        return data, hashlib.sha256(data).hexdigest()


class FakePersister:
    """Stands in for DbPersister; scripted per stage (a list of StepResults is consumed in order, the last one repeats)."""

    def __init__(self, **script):
        self.script = {"persist": [StepResult(S.DONE, "loaded", data={"status": "loaded", "action": "fill_existing"})],
                       "upload": [StepResult(S.DONE, "uploaded", data={"image": "uploaded", "store": "minio"})],
                       "record": [StepResult(S.DONE, "stored", data={"image": "stored"})]}
        self.script.update(script)
        self.calls = []
        self.closed = False

    def _next(self, name):
        self.calls.append(name)
        queue = self.script[name]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def persist(self, result):
        assert result["meta"]["media_id"] and result["source"]["sha256"]           # it gets the complete result.json content
        return self._next("persist")

    def upload_image(self, result, out_dir):
        assert (out_dir / "result.json").is_file()
        return self._next("upload")

    def record_image(self, result, out_dir):
        return self._next("record")

    def close(self):
        self.closed = True


def _settings(tmp_path, **env):
    base = {"BATCH_DATA_DIR": str(tmp_path / "data"), "BATCH_OUTPUT_DIR": str(tmp_path / "out"), "BATCH_MAX_ATTEMPTS": "3",
            "FILE_SERVER_ACCESS_KEY": "ak", "FILE_SERVER_SECRET_KEY": "sk", "MINIO_UPLOAD_ACCESS_KEY": "uak", "MINIO_UPLOAD_SECRET_KEY": "usk",
            "BATCH_AUTO_PERSIST": "yes", "BATCH_ALLOW_DB_WRITES": "yes"}
    base.update(env)
    return load_settings(base)


class Pipeline:
    """One worker setup with call counters for every stage."""

    def __init__(self, tmp_path, kind="ir", persister=None, minio=None, saved_images=1, **env):
        self.settings = _settings(tmp_path, **env)
        self.store = JobStore(self.settings.jobs_db)
        self.kind = kind
        self.minio = minio or FakeMinio()
        self.persister = persister if persister is not None else FakePersister()
        self.ocr_calls, self.extract_calls, self.saved_images = [], [], saved_images
        self.extract_result = None
        self.tmp_path = tmp_path

    def add(self, job_id="m1", key=IR_KEY, mode="server", kind=None):
        self.store.add_many([{"job_id": job_id, "kind": kind or self.kind, "source_path": key, "source_mode": mode,
                              "meta": {"media_id": job_id}}])

    def ocr(self, ctx):
        self.ocr_calls.append((ctx.job_id, ctx.doc.suffix, ctx.data[:4]))
        assert not hasattr(ctx, "path")
        return Outcome("done", {"meta": ctx.meta, "processing": {"pipeline": "fake"}, "images": {"saved": [], "dir": "images"}},
                       pages=2, summary={"status": "complete"})

    def extract(self, ctx, result):
        self.extract_calls.append(ctx.job_id)
        if self.extract_result is not None:
            return self.extract_result
        if self.saved_images:
            (ctx.out_dir / "images").mkdir(parents=True, exist_ok=True)
            (ctx.out_dir / "images" / "person image.jpeg").write_bytes(b"\xff\xd8\xff")
            result["images"] = {"total_found": 1, "unreadable": 0, "saved": [{"name": "person image.jpeg"}], "dir": "images"}
        return StepResult(S.DONE, data={"images": self.saved_images})

    def run(self, limit=1, **kw):
        """One claim by default (``once=True`` alone would drain the queue, retries included, in a single call)."""
        kind = kw.pop("kind", self.kind)
        extract = self.extract if kind == "ir" else None
        return run_worker(kind, f"{kind}-t", self.ocr, self.settings, once=True, limit=limit, log=lambda m: None,
                          extract_images_fn=extract, persister=self.persister, object_store=self.minio, **kw)

    def row(self, job_id="m1"):
        return self.store.get(job_id)

    def states(self, job_id="m1"):
        return S.states_of(self.row(job_id))

    def result(self, job_id="m1"):
        return json.loads((self.settings.output_dir / self.kind / Path(self.row(job_id)["result_path"]).relative_to(self.kind) / "result.json").read_text(encoding="utf-8"))

    def work_files(self):
        return [p for p in self.settings.work_dir.rglob("*") if p.is_file()]


# ---------------------------------------------------------------------------------------------------------------------
# the whole path
# ---------------------------------------------------------------------------------------------------------------------
def test_an_ir_goes_from_minio_through_every_stage_without_a_file_on_disk(tmp_path):
    p = Pipeline(tmp_path)
    p.add()
    p.run()
    assert p.minio.calls == [IR_KEY]                                      # the object key is the stored path, read once
    assert p.ocr_calls == [("m1", ".pdf", b"%PDF")]                       # OCR got the bytes (in a MemoryDoc), not a file
    assert p.states() == {s: "done" for s in S.STAGES}
    row = p.row()
    assert row["status"] == "done" and row["sha256"] == hashlib.sha256(PDF).hexdigest() and row["pages"] == 2
    assert json.loads(row["persist_json"]) == {"status": "loaded", "action": "fill_existing", "image": "uploaded", "store": "minio"} | {"image": "stored"}
    assert json.loads(row["summary_json"])["images"] == 1                 # the extraction stage updates the summary
    assert p.result()["images"]["saved"] == [{"name": "person image.jpeg"}] and p.result()["source"]["path"] == IR_KEY
    assert p.work_files() == [] and not list(p.settings.output_dir.rglob("*.pdf"))   # no original anywhere: only results and photographs
    assert p.persister.calls == ["persist", "upload", "record"] and p.persister.closed


def test_a_charge_sheet_has_no_photograph_stages(tmp_path):
    p = Pipeline(tmp_path, kind="cs")
    p.add(key="chargesheets/c1.pdf")
    p.minio.objects["chargesheets/c1.pdf"] = PDF
    p.run()
    assert p.row()["status"] == "done" and p.persister.calls == ["persist"] and p.extract_calls == []
    assert p.states()["images_upload"] == "pending"                       # never entered, never required


def test_without_both_switches_nothing_is_written_to_a_database(tmp_path):
    for name, env in (("no_auto", {"BATCH_AUTO_PERSIST": "no"}), ("no_kill_switch", {"BATCH_ALLOW_DB_WRITES": "no"})):
        p = Pipeline(tmp_path / name, persister=FakePersister(), **env)
        p.add()
        p.run()
        assert p.row()["status"] == "done"                                 # OCR + photographs extracted: that is all this job needs
        assert p.persister.calls == [] and p.states()["ocr_persist"] == "pending"


def test_a_local_test_file_is_never_loaded_into_a_database(tmp_path):
    p = Pipeline(tmp_path)
    local = tmp_path / "lab.pdf"
    local.write_bytes(PDF)
    p.add(job_id="local:abc", key=str(local), mode="local")
    p.run()
    assert p.row("local:abc")["status"] == "done" and p.persister.calls == [] and p.minio.calls == []
    assert p.ocr_calls[0][2] == b"%PDF"                                    # read into memory like everything else


# ---------------------------------------------------------------------------------------------------------------------
# stages fail and retry independently
# ---------------------------------------------------------------------------------------------------------------------
def test_when_only_the_database_step_fails_the_retry_does_not_fetch_or_read_the_file_again(tmp_path):
    down = StepResult(S.FAILED, "OperationalError [08006]", retryable=True)
    p = Pipeline(tmp_path, persister=FakePersister(persist=[down, StepResult(S.DONE, "loaded", data={"action": "fill_existing"})]))
    p.add()
    p.run()
    assert p.row()["status"] == "pending" and p.row()["attempts"] == 1                       # waiting for another go
    assert (p.states()["ocr"], p.states()["images_extract"], p.states()["ocr_persist"]) == ("done", "done", "failed")
    assert "ocr_persist" in p.row()["stage_errors_json"] and "08006" in p.row()["stage_errors_json"]
    assert p.persister.calls == ["persist"]                                                  # photographs wait for the report row
    p.run()                                                                                  # the next claim
    assert p.row()["status"] == "done" and p.states() == {s: "done" for s in S.STAGES}
    assert len(p.minio.calls) == 1 and len(p.ocr_calls) == 1 and len(p.extract_calls) == 1  # fetch, OCR, extraction each ran ONCE
    assert p.persister.calls == ["persist", "persist", "upload", "record"]
    assert p.row()["stage_errors_json"] is None and p.row()["attempts"] == 2


def test_a_photograph_that_cannot_be_stored_does_not_undo_or_repeat_the_loading(tmp_path):
    denied = StepResult(S.FAILED, "HTTP 403 AccessDenied", retryable=False)
    p = Pipeline(tmp_path, persister=FakePersister(upload=[denied, StepResult(S.DONE, "uploaded", data={"image": "uploaded"})]))
    p.add()
    p.run()
    row = p.row()
    assert row["status"] == "failed" and "images_upload: HTTP 403" in row["error"]            # not retryable: no point trying again by itself
    assert p.states()["ocr_persist"] == "done" and p.states()["images_upload"] == "failed" and p.states()["images_db"] == "pending"
    assert p.persister.calls == ["persist", "upload"]
    # after the upload key is fixed: only the failed stage (and what depends on it) runs
    assert p.store.requeue_failed(stage="images_upload") == 1
    p.run()
    assert p.row()["status"] == "done" and p.persister.calls == ["persist", "upload", "upload", "record"]   # loading was NOT repeated
    assert len(p.minio.calls) == 1 and len(p.ocr_calls) == 1 and len(p.extract_calls) == 1


def test_the_photograph_record_is_retried_without_uploading_again(tmp_path):
    p = Pipeline(tmp_path, persister=FakePersister(record=[StepResult(S.FAILED, "OperationalError", retryable=True),
                                                           StepResult(S.DONE, "stored", data={"image": "stored"})]))
    p.add()
    p.run()
    assert p.row()["status"] == "pending" and p.states()["images_upload"] == "done" and p.states()["images_db"] == "failed"
    p.run()
    assert p.row()["status"] == "done" and p.persister.calls == ["persist", "upload", "record", "record"]


def test_retries_are_limited_and_a_job_that_keeps_failing_ends_failed_with_its_reason(tmp_path):
    p = Pipeline(tmp_path, persister=FakePersister(persist=[StepResult(S.FAILED, "OperationalError", retryable=True)]))
    p.add()
    for _ in range(5):
        p.run()
    row = p.row()
    assert row["status"] == "failed" and row["attempts"] == 3 and "ocr_persist: OperationalError" in row["error"]
    assert p.states()["ocr"] == "done" and len(p.ocr_calls) == 1                              # the OCR work is kept, not redone
    assert p.store.requeue_failed(stage="ocr_persist") == 1                                   # the operator's command after the database is back
    p.persister.script["persist"] = [StepResult(S.DONE, "loaded", data={"action": "stage_new"})]
    p.run()
    assert p.row()["status"] == "done" and len(p.ocr_calls) == 1 and len(p.minio.calls) == 1


def test_results_made_before_automatic_loading_was_on_can_be_loaded_without_ocr_or_fetch(tmp_path):
    p = Pipeline(tmp_path, BATCH_AUTO_PERSIST="no")
    p.add()
    p.run()
    assert p.row()["status"] == "done" and p.persister.calls == []
    p.settings = _settings(tmp_path)                                                          # switch it on
    assert p.store.requeue_failed(stage="ocr_persist", include_pending=True) == 1
    p.run()
    assert p.row()["status"] == "done" and p.persister.calls == ["persist", "upload", "record"]
    assert len(p.minio.calls) == 1 and len(p.ocr_calls) == 1                                  # the old result.json was used


def test_a_report_without_a_person_photograph_makes_no_photograph_calls(tmp_path):
    p = Pipeline(tmp_path, saved_images=0)
    p.add()
    p.run()
    assert p.row()["status"] == "done" and p.persister.calls == ["persist"]
    assert (p.states()["images_upload"], p.states()["images_db"]) == ("skipped", "skipped")
    assert json.loads(p.row()["persist_json"])["image"] == "no_image"


def test_a_skipped_upload_settles_the_record_too(tmp_path):
    p = Pipeline(tmp_path, persister=FakePersister(upload=[StepResult(S.SKIPPED, "already_stored", data={"image": "already_stored"})]))
    p.add()
    p.run()
    assert p.row()["status"] == "done" and p.persister.calls == ["persist", "upload"]
    assert (p.states()["images_upload"], p.states()["images_db"]) == ("skipped", "skipped")


def test_photograph_extraction_fails_alone_and_is_redone_from_a_fresh_read_of_the_same_original(tmp_path):
    p = Pipeline(tmp_path)
    p.extract_result = StepResult(S.FAILED, "image extraction failed: MemoryError", retryable=True)
    p.add()
    p.run()
    assert p.row()["status"] == "pending" and p.states()["ocr_persist"] == "done" and p.states()["images_extract"] == "failed"
    assert p.persister.calls == ["persist"]                                                   # the report itself was loaded regardless
    p.extract_result = None
    p.run()
    assert p.row()["status"] == "done" and p.persister.calls == ["persist", "upload", "record"]
    assert len(p.ocr_calls) == 1 and len(p.minio.calls) == 2                                  # the original is needed again: ONE more read, no OCR
    assert p.work_files() == []


def test_if_the_original_changed_since_it_was_read_the_extraction_is_refused(tmp_path):
    p = Pipeline(tmp_path)
    p.extract_result = StepResult(S.FAILED, "image extraction failed: MemoryError", retryable=True)
    p.add()
    p.run()
    p.minio.objects[IR_KEY] = PDF + b" edited"                                                # someone replaced the object
    p.extract_result = None
    p.run()
    assert p.row()["status"] == "failed" and "changed since it was read" in p.row()["error"] and p.extract_calls == ["m1"]


def test_a_lost_result_file_starts_the_file_again(tmp_path):
    p = Pipeline(tmp_path, persister=FakePersister(persist=[StepResult(S.FAILED, "OperationalError", retryable=True), StepResult(S.DONE, "loaded")]))
    p.add()
    p.run()
    (p.settings.output_dir / p.row()["result_path"] / "result.json").unlink()
    p.run()
    assert p.row()["status"] == "done" and len(p.ocr_calls) == 2 and len(p.minio.calls) == 2


# ---------------------------------------------------------------------------------------------------------------------
# the fetch stage and the other ways a file ends
# ---------------------------------------------------------------------------------------------------------------------
def test_a_missing_or_oversize_original_fails_at_fetch_without_retrying(tmp_path):
    p = Pipeline(tmp_path, BATCH_MAX_FILE_MB="1")
    p.add(job_id="gone", key="interrogations/interrogationreport/gone.pdf")
    p.add(job_id="big", key="interrogations/interrogationreport/big.pdf")
    p.minio.objects["interrogations/interrogationreport/big.pdf"] = b"%PDF" + b"x" * (2 * 1024 * 1024)
    p.run(limit=2)
    for jid in ("gone", "big"):
        row = p.row(jid)
        assert row["status"] == "failed" and row["attempts"] == 1 and p.states(jid)["fetch"] == "failed"
    assert "larger than" in p.row("big")["error"] and p.ocr_calls == [] and p.persister.calls == []


def test_a_transient_download_error_is_retried(tmp_path):
    p = Pipeline(tmp_path)
    p.minio.fail = [FileServerError("HTTP 503", retryable=True)]
    p.add()
    p.run()
    assert p.row()["status"] == "pending" and p.states()["fetch"] == "failed"
    p.run()
    assert p.row()["status"] == "done" and p.states()["fetch"] == "done"


def test_a_stored_disk_path_is_never_used_as_an_object_key(tmp_path):
    p = Pipeline(tmp_path)
    p.add(job_id="old", key="C:\\media\\files\\a.pdf")
    p.run()
    assert p.row("old")["status"] == "failed" and p.minio.calls == [] and "not a MinIO object key" in p.row("old")["error"]


def test_missing_read_key_fails_fast_and_clearly(tmp_path):
    p = Pipeline(tmp_path, FILE_SERVER_ACCESS_KEY="", FILE_SERVER_SECRET_KEY="")
    p.add()
    p.run()
    assert p.row()["status"] == "failed" and "FILE_SERVER_ACCESS_KEY" in p.row()["error"] and p.minio.calls == []


def test_identical_bytes_under_another_id_are_a_duplicate_and_not_loaded_twice(tmp_path):
    p = Pipeline(tmp_path)
    p.minio.objects["interrogations/interrogationreport/m2.pdf"] = PDF
    p.add()
    p.run()
    p.add(job_id="m2", key="interrogations/interrogationreport/m2.pdf")
    p.run()
    assert p.row("m2")["status"] == "duplicate" and p.persister.calls == ["persist", "upload", "record"]
    assert len(p.ocr_calls) == 1


def test_a_file_that_is_not_pdf_word_or_image_is_unsupported(tmp_path):
    p = Pipeline(tmp_path, minio=FakeMinio({IR_KEY: b"not a format this pipeline reads at all"}))
    p.add()
    p.run()
    assert p.row()["status"] == "unsupported" and p.ocr_calls == [] and p.persister.calls == []


def test_a_crashing_ocr_is_retried_as_a_whole_and_named_in_the_error(tmp_path):
    p = Pipeline(tmp_path)

    def boom(ctx):
        raise RuntimeError("cannot read page")

    p.ocr = boom
    p.add()
    p.run()
    assert p.row()["status"] == "pending" and p.states()["ocr"] == "failed" and p.row()["error"] == "ocr: RuntimeError: cannot read page"
    p.run()
    p.run()
    assert p.row()["status"] == "failed" and p.row()["attempts"] == 3 and p.persister.calls == []


def test_an_ocr_that_found_no_text_is_failed_not_retried_and_nothing_is_loaded(tmp_path):
    p = Pipeline(tmp_path)
    p.ocr = lambda ctx: Outcome("failed", {"processing": {"status": "failed"}}, error="no usable text could be read")
    p.add()
    p.run()
    assert p.row()["status"] == "failed" and p.row()["attempts"] == 1 and p.persister.calls == []
    assert (p.settings.output_dir / p.row()["result_path"] / "result.json").is_file()


def test_the_default_persister_is_created_only_when_loading_is_switched_on(tmp_path, monkeypatch):
    created = []

    class Spy(FakePersister):
        def __init__(self, settings, kind):
            super().__init__()
            created.append((settings.auto_persist_enabled, kind))

    monkeypatch.setattr("ocr_batch.persist.DbPersister", Spy)
    for env, expected in (({"BATCH_AUTO_PERSIST": "no"}, []), ({}, [(True, "ir")])):
        created.clear()
        s = _settings(tmp_path / str(len(env)), **env)
        run_worker("ir", "ir-t", lambda ctx: Outcome("done", {}), s, once=True, log=lambda m: None)
        assert created == expected

