"""Worker-side persistence: what a worker does with a finished ``result.json`` when ``BATCH_AUTO_PERSIST=yes``.

It calls the loader in ``ocr_batch.apply`` unchanged (``load_ir`` / ``load_chargesheet`` / ``plan_image`` / ``upload_image`` /
``record_image``), so the business rules are exactly the ones ``apply`` has always had. This module only adds what an unattended
worker needs around them: one long-lived write connection per worker process (reopened when it breaks), the double switch
(``BATCH_AUTO_PERSIST`` and ``BATCH_ALLOW_DB_WRITES=yes``, the database name guard of ``connect_write``), and an honest account
of every outcome as a ``StepResult`` (done / skipped / failed, and whether trying again could help).

Error text is built from the exception TYPE, the SQLSTATE and the server's primary message only: never the DETAIL line, which
can hold row values. ``psycopg2`` is imported when first needed (the IR and charge-sheet interpreters both have it).
"""

from __future__ import annotations

import traceback
import os
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from ocr_batch import stages as S
from ocr_batch.stages import StepResult

# SQLSTATE classes where trying again later can succeed: connection, transaction rollback, resources, operator, system
_RETRYABLE_CLASSES = ("08", "40", "53", "57", "58")


def classify_db_error(exc: BaseException) -> Tuple[bool, str]:
    """(retryable, short message without data values)."""
    pgcode = getattr(exc, "pgcode", None)
    diag = getattr(exc, "diag", None)
    primary = getattr(diag, "message_primary", None) if diag is not None else None
    msg = type(exc).__name__ + (f" [{pgcode}]" if pgcode else "")
    if primary:
        msg += ": " + " ".join(str(primary).split())[:120]
    retryable = bool(pgcode and pgcode[:2] in _RETRYABLE_CLASSES)
    try:
        import psycopg2

        if isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError)):
            retryable = True
    except ImportError:
        pass
    return retryable, msg


class DbPersister:
    """Loads one worker's results into the database. One instance per worker process; not thread-safe (workers are single-threaded)."""

    def __init__(self, settings, kind: str, connector: Optional[Callable[[Any], Any]] = None):
        self.settings = settings
        self.kind = kind
        self._connector = connector  # tests inject a connection factory; production uses apply.connect_write
        self._conn: Any = None

    # -- connection -------------------------------------------------------------------------------------------------
    def _connection(self):
        if self._conn is None or getattr(self._conn, "closed", 0):
            if self._connector is not None:
                self._conn = self._connector(self.settings)
            else:
                from ocr_batch import apply as A

                self._conn = A.connect_write(self.settings)  # every guard is checked here
        return self._conn

    def _drop(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def close(self) -> None:
        self._drop()

    def _guard(self, fn: Callable[[Any], StepResult]) -> StepResult:
        try:
            return fn(self._connection())
        except Exception as exc:  # noqa: BLE001 - one bad file must never stop the worker
            from ocr_batch import apply as A

            if isinstance(exc, A.WritesNotAllowed):
                return StepResult(S.FAILED, str(exc)[:200], retryable=False)
            retryable, msg = classify_db_error(exc)
            if os.environ.get("BATCH_DEBUG"):
                traceback.print_exc()
            self._drop()  # a rolled-back, fresh connection for the next file (cheap, and never a half-open transaction)
            return StepResult(S.FAILED, msg, retryable=retryable)

    # -- stage: ocr_persist -----------------------------------------------------------------------------------------
    def persist(self, result: Dict[str, Any]) -> StepResult:
        from ocr_batch import apply as A

        def run(conn) -> StepResult:
            if self.kind == "ir":
                out = A.load_ir(conn, result, insert_new=False)
                data = {"status": out.get("status"), "action": out.get("action"), "filled": len(out.get("filled_columns") or []),
                        "child_tables": len(out.get("child_rows_added") or {}), "report_id": out.get("report_id")}
                return StepResult(S.DONE, out.get("status", ""), data=data)
            out = A.load_chargesheet(conn, result)
            if out.get("status") == "skipped_no_text":
                return StepResult(S.SKIPPED, "no text to store", data={"status": out["status"]})
            return StepResult(S.DONE, out.get("status", ""), data={"status": out.get("status")})

        return self._guard(run)

    # -- stages: images_upload / images_db (interrogation reports) --------------------------------------------------
    def upload_image(self, result: Dict[str, Any], out_dir: Path) -> StepResult:
        """Find out whether there is a photograph to store, then PutObject it (MinIO) and confirm. No database row is written."""
        from ocr_batch import apply as A

        def run(conn) -> StepResult:
            plan = A.plan_image(conn, result, out_dir)
            if plan["status"] in ("no_image", "skipped_no_ir54_row", "skipped_has_photo"):
                return StepResult(S.SKIPPED, plan["status"], data={"image": plan["status"]})
            if plan["status"] != "ready":
                return StepResult(S.FAILED, plan.get("detail", "photograph not usable"), retryable=bool(plan.get("retryable", True)))
            resp = A.upload_image(plan, self.settings)
            if resp.get("error"):
                if resp["error"] == "exists_different":
                    # another report of the same person may have stored its photograph under this name meanwhile
                    again = A.plan_image(conn, result, out_dir)
                    if again["status"] == "skipped_has_photo":
                        return StepResult(S.SKIPPED, "skipped_has_photo", data={"image": "skipped_has_photo"})
                return StepResult(S.FAILED, str(resp.get("message"))[:160], retryable=bool(resp.get("retryable", False)))
            keep = {k: resp.get(k) for k in ("fileName", "viewUrl", "downloadUrl", "fileUrl", "store", "already_present", "etag", "size")}
            S.save_state(out_dir, "image_upload", {"resp": keep, "folder": plan["folder"], "filename": plan["filename"]})
            return StepResult(S.DONE, "already stored" if resp.get("already_present") else "uploaded",
                              data={"image": "uploaded", "store": resp.get("store", "tomcat"),
                                    "already_present": bool(resp.get("already_present"))})

        return self._guard(run)

    def record_image(self, result: Dict[str, Any], out_dir: Path) -> StepResult:
        """Write the IR-54 documents row, the profile row and the report's ``images`` entry for the photograph already stored."""
        from ocr_batch import apply as A

        def run(conn) -> StepResult:
            saved = S.load_state(out_dir).get("image_upload") or {}
            if not saved.get("resp"):
                return StepResult(S.FAILED, "no record of the photograph upload; run retry-failed --stage images_upload",
                                  retryable=False)
            plan = A.plan_image(conn, result, out_dir)
            if plan["status"] != "ready":
                if plan["status"] == "failed":
                    return StepResult(S.FAILED, plan.get("detail", "photograph not usable"), retryable=bool(plan.get("retryable", True)))
                return StepResult(S.SKIPPED, plan["status"], data={"image": plan["status"]})
            out = A.record_image(conn, result, plan, saved["resp"], self.settings)
            if out["status"] == "stored":
                return StepResult(S.DONE, "stored", data={"image": "stored", "profile_row": bool(out.get("profile_row"))})
            return StepResult(S.SKIPPED, out["status"], data={"image": out["status"]})

        return self._guard(run)
