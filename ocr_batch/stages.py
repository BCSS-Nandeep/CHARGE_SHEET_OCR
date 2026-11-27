"""The stages of one file, tracked independently in the SQLite queue (no PostgreSQL tables are involved). Standard library only.

    fetch -> ocr -> images_extract (IR) -> ocr_persist -> images_upload (IR) -> images_db (IR)

Every stage has its own status (``pending`` = not run yet, ``done``, ``failed``, ``skipped``) in a ``<stage>_status`` column of the
``jobs`` table, so a failure at one stage never repeats the stages before it: OCR succeeded and the database was down -> only
``ocr_persist`` runs again, from ``result.json``, without fetching the original again. The job's own ``status`` is a roll-up.

Dependencies (what must be ``done``/``skipped`` before a stage can run): ``ocr_persist`` needs ``ocr``; ``images_extract`` needs
``ocr``; ``images_upload`` needs ``images_extract`` and ``ocr_persist``; ``images_db`` needs ``images_upload``. Charge sheets never
enter the image stages.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple

STAGES: Tuple[str, ...] = ("fetch", "ocr", "ocr_persist", "images_extract", "images_upload", "images_db")
IR_ONLY: Tuple[str, ...] = ("images_extract", "images_upload", "images_db")

PENDING, DONE, FAILED, SKIPPED = "pending", "done", "failed", "skipped"
SETTLED = (DONE, SKIPPED)


@dataclass
class StepResult:
    """What one stage reports. ``detail`` is a short reason (never document text); ``data`` holds small facts without personal
    data (they end up in the queue's ``persist_json``)."""

    status: str  # 'done' | 'skipped' | 'failed'
    detail: str = ""
    retryable: bool = True  # only meaningful for 'failed': would trying again help?
    data: Dict[str, Any] = field(default_factory=dict)

# what has to be redone when a stage is redone (a downstream result was derived from it)
DOWNSTREAM: Dict[str, Tuple[str, ...]] = {
    "fetch": STAGES[1:],
    "ocr": STAGES[2:],
    "ocr_persist": ("images_upload", "images_db"),
    "images_extract": ("images_upload", "images_db"),
    "images_upload": ("images_db",),
    "images_db": (),
}


def column(stage: str) -> str:
    if stage not in STAGES:
        raise ValueError(f"unknown stage '{stage}' (one of: {', '.join(STAGES)})")
    return f"{stage}_status"


def applicable(kind: str) -> Tuple[str, ...]:
    return tuple(s for s in STAGES if kind == "ir" or s not in IR_ONLY)


def states_of(row: Mapping[str, Any]) -> Dict[str, str]:
    """{stage: status} of a jobs row (an empty cell means 'pending')."""
    keys = row.keys() if hasattr(row, "keys") else ()
    return {s: (row[column(s)] if column(s) in keys and row[column(s)] else PENDING) for s in STAGES}


def required_stages(kind: str, settings, source_mode: str = "server") -> Tuple[str, ...]:
    """The stages a job must have settled to count as ``done`` with these settings.

    Loading into the database (and the photograph upload) is part of a job only for files that came from the server and only
    while ``BATCH_AUTO_PERSIST=yes`` and ``BATCH_ALLOW_DB_WRITES=yes``; a local test file is never written to any database."""
    required = ["fetch", "ocr"]
    if kind == "ir":
        required.append("images_extract")
    if source_mode == "server" and settings.auto_persist_enabled:
        required.append("ocr_persist")
        if kind == "ir" and settings.image_upload_target:
            required += ["images_upload", "images_db"]
    return tuple(required)


def rollup(states: Mapping[str, str], required: Iterable[str], retryable_failure: bool, attempts: int, max_attempts: int) -> str:
    """The job status for these stage states: ``done`` | ``pending`` (run again, resuming at the first unsettled stage) | ``failed``."""
    required = tuple(required)
    if all(states.get(s, PENDING) in SETTLED for s in required):
        return DONE
    if any(states.get(s) == FAILED for s in required):
        return "pending" if (retryable_failure and attempts < max_attempts) else FAILED
    return FAILED  # a stage that should have run did not (should not happen); never loop on it


# ---------------------------------------------------------------------------------------------------------------------
# small per-job state that is not a status (e.g. what the photograph upload returned, for a database-only retry)
# ---------------------------------------------------------------------------------------------------------------------
STATE_FILE = "stage_state.json"


def load_state(out_dir: Path) -> Dict[str, Any]:
    try:
        with open(out_dir / STATE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(out_dir: Path, key: str, value: Optional[Dict[str, Any]]) -> None:
    state = load_state(out_dir)
    if value is None:
        state.pop(key, None)
    else:
        state[key] = value
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = out_dir / (STATE_FILE + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, separators=(",", ":"), default=str)
    os.replace(tmp, out_dir / STATE_FILE)
