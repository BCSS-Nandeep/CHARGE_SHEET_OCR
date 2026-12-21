#!/usr/bin/env python3
"""Summarize why IR jobs failed in jobs.db."""
from __future__ import annotations

import re
import sqlite3
from collections import Counter

from ocr_batch.config import load_settings


def bucket(msg: str) -> str:
    m = (msg or "").strip()
    low = m.lower()
    if not m:
        return "(empty)"
    if "no usable text" in low:
        return "no usable text (OCR empty / unreadable)"
    if "vlm" in low and ("500" in low or "circuit" in low or "timeout" in low or "unreachable" in low):
        return "VLM error/timeout/circuit"
    if "wrong document" in low or "not an interrogation" in low or "reject" in low:
        return "wrong-document / IR gate reject"
    if "duplicate" in low:
        return "duplicate"
    if "images_upload" in low or "minio" in low or "upload" in low:
        return "image upload / MinIO"
    if "ocr_persist" in low or "persist" in low:
        return "ocr_persist / DB write"
    if "timeout" in low:
        return "timeout"
    if "pdf" in low or "decrypt" in low or "password" in low:
        return "PDF open/decrypt"
    # keep short unique-ish prefix
    return re.sub(r"\s+", " ", m)[:120]


def main() -> None:
    s = load_settings()
    c = sqlite3.connect(s.jobs_db)
    c.row_factory = sqlite3.Row
    cols = [r[1] for r in c.execute("PRAGMA table_info(jobs)")]
    print("jobs columns:", ", ".join(cols))
    n = c.execute("select count(*) from jobs where kind='ir' and status='failed'").fetchone()[0]
    print(f"IR failed total: {n}")

    err_col = next((x for x in ("error", "last_error", "fail_reason", "message", "detail") if x in cols), None)
    stage_col = "stage" if "stage" in cols else ("failed_stage" if "failed_stage" in cols else None)

    if stage_col:
        print(f"\n=== by {stage_col} ===")
        for r in c.execute(
            f"select coalesce({stage_col},'(null)') s, count(*) n from jobs "
            f"where kind='ir' and status='failed' group by 1 order by n desc"
        ):
            print(f"{r['n']:5d}  {r['s']}")

    if err_col:
        print(f"\n=== by {err_col} bucket ===")
        buckets: Counter[str] = Counter()
        raw: Counter[str] = Counter()
        for r in c.execute(
            f"select {err_col} from jobs where kind='ir' and status='failed'"
        ):
            msg = r[0] if r[0] is not None else ""
            buckets[bucket(str(msg))] += 1
            raw[re.sub(r"\s+", " ", str(msg))[:140] or "(empty)"] += 1
        for k, v in buckets.most_common(20):
            print(f"{v:5d}  {k}")
        print(f"\n=== top raw {err_col} (top 15) ===")
        for k, v in raw.most_common(15):
            print(f"{v:5d}  {k}")

    # attempts distribution if present
    if "attempts" in cols:
        print("\n=== attempts among failed IR ===")
        for r in c.execute(
            "select attempts, count(*) n from jobs where kind='ir' and status='failed' "
            "group by 1 order by 1"
        ):
            print(f"  attempts={r['attempts']}: {r['n']}")


if __name__ == "__main__":
    main()
