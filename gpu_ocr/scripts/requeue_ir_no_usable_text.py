#!/usr/bin/env python3
"""Requeue IR jobs that failed with 'no usable text' for VLM empty-OCR rescue."""
from __future__ import annotations

import sqlite3

from ocr_batch.config import load_settings
from ocr_batch import stages as S


def main() -> None:
    s = load_settings()
    c = sqlite3.connect(s.jobs_db)
    ids = [
        r[0]
        for r in c.execute(
            "select job_id from jobs where kind='ir' and status='failed' "
            "and ifnull(error,'') like '%no usable text%'"
        )
    ]
    print(f"candidates={len(ids)}")
    if not ids:
        return
    # Reset OCR and downstream IR stages so extract/persist/photos run again after rescue.
    redo = ("ocr", "images_extract", "ocr_persist", "images_upload", "images_db")
    reset_sql = ", ".join(f"{S.column(st)}=NULL" for st in redo)
    cur = c.execute(
        f"UPDATE jobs SET status='pending', attempts=0, error=NULL, stage_errors_json=NULL, "
        f"worker=NULL, heartbeat_at=NULL, started_at=NULL, finished_at=NULL, {reset_sql} "
        f"WHERE kind='ir' AND status='failed' AND ifnull(error,'') LIKE '%no usable text%'"
    )
    c.commit()
    print(f"requeued={cur.rowcount}")


if __name__ == "__main__":
    main()
