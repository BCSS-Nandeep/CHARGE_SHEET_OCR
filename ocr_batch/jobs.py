"""Durable job queue in SQLite (WAL) shared by the runner and every worker process. Standard library only.

One row per file. A worker claims a row atomically, heartbeats while it works, and finishes it. A row whose worker died
is put back by ``requeue_stale``. Nothing here holds document text: results go to files under the output folder.
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  job_id        TEXT PRIMARY KEY,          -- media_id (or local:<sha>) : one file
  kind          TEXT NOT NULL,             -- 'ir' | 'cs'
  status        TEXT NOT NULL DEFAULT 'pending',  -- pending|running|done|failed|unsupported|duplicate|skipped
  priority      INTEGER NOT NULL DEFAULT 0,
  source_path   TEXT,                      -- path on the file server, or a local path
  source_mode   TEXT NOT NULL DEFAULT 'server',   -- 'server' | 'local'
  meta_json     TEXT NOT NULL DEFAULT '{}',-- ids + the CCTNS values used to cross-check the OCR (no OCR text)
  attempts      INTEGER NOT NULL DEFAULT 0,
  worker        TEXT,
  sha256        TEXT,
  size_bytes    INTEGER,
  detected_kind TEXT,
  pages         INTEGER,
  seconds       REAL,
  summary_json  TEXT,                      -- small outcome summary (status, flags, counts)
  result_path   TEXT,                      -- result folder, relative to the output dir
  error         TEXT,
  heartbeat_at  REAL,
  started_at    REAL,
  finished_at   REAL,
  created_at    REAL NOT NULL DEFAULT (strftime('%s','now'))
);
CREATE INDEX IF NOT EXISTS jobs_pick ON jobs(kind, status, priority DESC, created_at);
CREATE INDEX IF NOT EXISTS jobs_sha ON jobs(sha256);
"""


class JobStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(SCHEMA)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=60, isolation_level=None)  # autocommit; we BEGIN explicitly
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=60000")
        try:
            yield conn
        finally:
            conn.close()

    # ---- producing ---------------------------------------------------------------------------------------------
    def add_many(self, rows: List[Dict[str, Any]]) -> int:
        """Insert jobs that do not exist yet (re-running the manifest never resets finished work)."""
        added = 0
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            for r in rows:
                cur = c.execute(
                    "INSERT OR IGNORE INTO jobs(job_id, kind, source_path, source_mode, meta_json, priority) "
                    "VALUES (?,?,?,?,?,?)",
                    (r["job_id"], r["kind"], r["source_path"], r.get("source_mode", "server"),
                     json.dumps(r.get("meta") or {}, ensure_ascii=False), int(r.get("priority", 0))),
                )
                added += cur.rowcount
            c.execute("COMMIT")
        return added

    # ---- consuming ---------------------------------------------------------------------------------------------
    def claim(self, kind: str, worker: str, max_attempts: int) -> Optional[sqlite3.Row]:
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute(
                "SELECT * FROM jobs WHERE kind=? AND status='pending' AND attempts<? "
                "ORDER BY priority DESC, created_at, job_id LIMIT 1",
                (kind, max_attempts),
            ).fetchone()
            if row is None:
                c.execute("COMMIT")
                return None
            now = time.time()
            c.execute(
                "UPDATE jobs SET status='running', worker=?, attempts=attempts+1, started_at=?, heartbeat_at=?, error=NULL "
                "WHERE job_id=?",
                (worker, now, now, row["job_id"]),
            )
            fresh = c.execute("SELECT * FROM jobs WHERE job_id=?", (row["job_id"],)).fetchone()
            c.execute("COMMIT")
            return fresh

    def heartbeat(self, job_id: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE jobs SET heartbeat_at=? WHERE job_id=?", (time.time(), job_id))

    def finish(self, job_id: str, status: str, **fields: Any) -> None:
        allowed = {"sha256", "size_bytes", "detected_kind", "pages", "seconds", "summary_json", "result_path", "error"}
        cols = {k: v for k, v in fields.items() if k in allowed}
        sets = ", ".join(f"{k}=?" for k in cols)
        args = list(cols.values())
        with self._conn() as c:
            c.execute(
                f"UPDATE jobs SET status=?, finished_at=?, heartbeat_at=?{', ' + sets if sets else ''} WHERE job_id=?",
                [status, time.time(), time.time(), *args, job_id],
            )

    def retry_or_fail(self, job_id: str, error: str, retryable: bool, max_attempts: int) -> str:
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT attempts FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            attempts = row["attempts"] if row else max_attempts
            status = "pending" if (retryable and attempts < max_attempts) else "failed"
            c.execute(
                "UPDATE jobs SET status=?, error=?, finished_at=?, heartbeat_at=? WHERE job_id=?",
                (status, error[:400], time.time(), time.time(), job_id),
            )
            c.execute("COMMIT")
            return status

    def find_done_by_sha(self, sha256: str, exclude_job: str) -> Optional[str]:
        with self._conn() as c:
            row = c.execute(
                "SELECT job_id FROM jobs WHERE sha256=? AND status='done' AND job_id<>? LIMIT 1", (sha256, exclude_job)
            ).fetchone()
            return row["job_id"] if row else None

    def set_sha(self, job_id: str, sha256: str, size: int) -> None:
        with self._conn() as c:
            c.execute("UPDATE jobs SET sha256=?, size_bytes=? WHERE job_id=?", (sha256, size, job_id))

    # ---- supervision -------------------------------------------------------------------------------------------
    def requeue_stale(self, older_than_seconds: int, max_attempts: int) -> int:
        cutoff = time.time() - older_than_seconds
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            cur = c.execute(
                "UPDATE jobs SET status=CASE WHEN attempts<? THEN 'pending' ELSE 'failed' END, "
                "error=COALESCE(error,'worker stopped before finishing') "
                "WHERE status='running' AND heartbeat_at<?",
                (max_attempts, cutoff),
            )
            c.execute("COMMIT")
            return cur.rowcount

    def fail_exhausted(self, max_attempts: int) -> int:
        """Pending jobs that used all their attempts will never be claimed: mark them failed so the run can end."""
        with self._conn() as c:
            cur = c.execute(
                "UPDATE jobs SET status='failed', error=COALESCE(error,'gave up after repeated attempts') "
                "WHERE status='pending' AND attempts>=?", (max_attempts,))
            return cur.rowcount

    def requeue_failed(self, kind: Optional[str] = None) -> int:
        with self._conn() as c:
            q = "UPDATE jobs SET status='pending', attempts=0, error=NULL WHERE status='failed'"
            args: list = []
            if kind:
                q += " AND kind=?"
                args.append(kind)
            return c.execute(q, args).rowcount

    def running_workers(self) -> List[sqlite3.Row]:
        with self._conn() as c:
            return c.execute("SELECT worker, job_id, heartbeat_at, started_at FROM jobs WHERE status='running'").fetchall()

    def release_running(self, worker_prefix: str) -> int:
        """Put back what a worker that is being stopped was holding."""
        with self._conn() as c:
            cur = c.execute(
                "UPDATE jobs SET status='pending', error='worker stopped' WHERE status='running' AND worker LIKE ?",
                (worker_prefix + "%",),
            )
            return cur.rowcount

    def stats(self) -> Dict[str, Dict[str, int]]:
        out: Dict[str, Dict[str, int]] = {}
        with self._conn() as c:
            for r in c.execute("SELECT kind, status, COUNT(*) n FROM jobs GROUP BY kind, status"):
                out.setdefault(r["kind"], {})[r["status"]] = r["n"]
        return out

    def timing(self) -> Dict[str, Dict[str, float]]:
        out: Dict[str, Dict[str, float]] = {}
        with self._conn() as c:
            for r in c.execute(
                "SELECT kind, COUNT(*) n, AVG(seconds) avg_s, SUM(pages) pages FROM jobs WHERE status='done' GROUP BY kind"
            ):
                out[r["kind"]] = {"done": r["n"], "avg_seconds": round(r["avg_s"] or 0, 2), "pages": r["pages"] or 0}
        return out

    def rows(self, status: Optional[str] = None, kind: Optional[str] = None, limit: int = 100) -> List[sqlite3.Row]:
        q, args = "SELECT * FROM jobs WHERE 1=1", []
        if status:
            q += " AND status=?"; args.append(status)
        if kind:
            q += " AND kind=?"; args.append(kind)
        q += " ORDER BY finished_at DESC LIMIT ?"; args.append(limit)
        with self._conn() as c:
            return c.execute(q, args).fetchall()
