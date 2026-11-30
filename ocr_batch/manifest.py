"""Build the job list from the DOPAMS database. READ ONLY: every connection is opened as a read-only session and only
SELECT statements are issued. Needs psycopg2 (IR interpreter / runner only).

One job per file that the ETL reports as ``VERIFIED_ACCESSIBLE`` (a HEAD against MinIO) AND that is not stored yet: files whose
OCR is already in ``ir_db."Ir_54_OcrReports"`` / ``public.chargesheet_ocr`` are left out (``NOT EXISTS``). The job's source
is ``media_unified.resolved_relative_path``, which IS the MinIO object key; a row that has only a local disk path is not queued
(that file is not in MinIO, so there is nothing to read). Charge-sheet jobs include both ``chargesheet`` uploads
(``chargesheets/…``) and ``court`` / ``COURT`` scanned copies (``Investigation/…``). Each job carries the CCTNS values of the
same crime / person, used afterwards to cross-check what the OCR read (they are never written back).
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterator, List, Optional

from ocr_batch import fileserver
from ocr_batch.config import BatchSettings

# the MinIO object key (what ETL3 wrote and HEAD-checked); the old fallback to source_local_path (a disk path) is gone
_KEY = "NULLIF(BTRIM(m.resolved_relative_path), '')"

IR_DEST = 'ir_db."Ir_54_OcrReports"'
CS_DEST = "public.chargesheet_ocr"
# media_id is TEXT UNIQUE in both tables; the cast is on the media_unified side so the unique index is used
IR_NOT_LOADED = f"  AND NOT EXISTS (SELECT 1 FROM {IR_DEST} r WHERE r.media_id = m.media_id::text)\n"
CS_NOT_LOADED = f"  AND NOT EXISTS (SELECT 1 FROM {CS_DEST} r WHERE r.media_id = m.media_id::text)\n"


def ir_sql(not_loaded: bool = True) -> str:
    return f"""
SELECT DISTINCT ON (m.media_id)
       m.media_id, m.attachment_category, m.parent_entity_id AS report_id,
       {_KEY} AS path,
       iu.crime_id, iu.person_id,
       COALESCE(c.fir_num, cu.fir_num) AS fir_num, c.ps_name, c.district_name,
       p.full_name, p.relative_name
FROM public.media_unified m
JOIN public.interrogation_unified iu ON iu.interrogation_report_id = m.parent_entity_id
LEFT JOIN be_read.crime c ON c.crime_id = iu.crime_id
LEFT JOIN public.crimes_unified cu ON cu.crime_id = iu.crime_id
LEFT JOIN public.persons_unified p ON p.person_id = iu.person_id
WHERE m.attachment_category = 'interrogation/INTERROGATION_REPORT'
  AND m.availability_status::text = 'VERIFIED_ACCESSIBLE'
  AND {_KEY} IS NOT NULL
{IR_NOT_LOADED if not_loaded else ''}ORDER BY m.media_id
"""


def cs_sql(not_loaded: bool = True) -> str:
    """Charge-sheet uploads (``chargesheets/…``) plus court scanned copies (``Investigation/…``, category ``COURT``).

    Court rows do not join ``chargesheets_source`` (their ``parent_entity_id`` is a crime id); they are linked through
    ``parent_crime_id`` / ``parent_entity_id`` → ``crimes_unified``.
    """
    not_loaded_sql = CS_NOT_LOADED if not_loaded else ""
    return f"""
SELECT DISTINCT ON (media_id)
       media_id, parent_entity_type, attachment_category, charge_sheet_id, path,
       crime_id, chargesheet_no, court_name, court_case_num, source_module,
       fir_num, ps_name, district_name
FROM (
  SELECT m.media_id, m.parent_entity_type, m.attachment_category, m.parent_entity_id AS charge_sheet_id,
         {_KEY} AS path,
         u.crime_id, u.chargesheet_no, u.court_name, u.court_case_num, u.source_module,
         COALESCE(c.fir_num, cu.fir_num) AS fir_num, c.ps_name, c.district_name
  FROM public.media_unified m
  JOIN public.chargesheets_source s ON s.payload->>'charge_sheet_id' = m.parent_entity_id
  JOIN public.chargesheets_unified u ON u.source_record_id = s.source_record_id
  LEFT JOIN be_read.crime c ON c.crime_id = u.crime_id
  LEFT JOIN public.crimes_unified cu ON cu.crime_id = u.crime_id
  WHERE m.parent_entity_type = 'chargesheet'
    AND m.availability_status::text = 'VERIFIED_ACCESSIBLE'
    AND {_KEY} IS NOT NULL
{not_loaded_sql}
  UNION ALL

  SELECT m.media_id, m.parent_entity_type, m.attachment_category, m.parent_entity_id AS charge_sheet_id,
         {_KEY} AS path,
         cu.crime_id, NULL::text AS chargesheet_no, NULL::text AS court_name, NULL::text AS court_case_num,
         m.source_module,
         COALESCE(c.fir_num, cu.fir_num) AS fir_num, c.ps_name, c.district_name
  FROM public.media_unified m
  LEFT JOIN public.crimes_unified cu
         ON cu.crime_id = COALESCE(NULLIF(BTRIM(m.parent_crime_id), ''), m.parent_entity_id)
  LEFT JOIN be_read.crime c ON c.crime_id = cu.crime_id
  WHERE m.parent_entity_type = 'court'
    AND m.attachment_category = 'COURT'
    AND m.availability_status::text = 'VERIFIED_ACCESSIBLE'
    AND {_KEY} IS NOT NULL
{not_loaded_sql}) cs_media
ORDER BY media_id
"""


IR_SQL = ir_sql(True)
CS_SQL = cs_sql(True)


APP_DATABASE = "dopams_cctns_v2"  # the database the DOPAMS application itself uses; the only one this layer reads


def connect_readonly(settings: BatchSettings):
    import os

    import psycopg2

    if not settings.configured_for_db:
        raise RuntimeError("database settings missing: set BATCH_PG_HOST / BATCH_PG_USER / BATCH_PG_PASSWORD (or UNIFIED_PG_*)")
    if settings.pg_database != APP_DATABASE and not os.environ.get("BATCH_ALLOW_OTHER_DB"):
        raise RuntimeError(f"refusing to read database '{settings.pg_database}': this layer works on '{APP_DATABASE}' only")
    conn = psycopg2.connect(
        host=settings.pg_host, port=settings.pg_port, dbname=settings.pg_database,
        user=settings.pg_user, password=settings.pg_password, connect_timeout=15,
        application_name="ocr_batch_manifest_readonly",
        options="-c default_transaction_read_only=on -c statement_timeout=600000",
    )
    conn.set_session(readonly=True, autocommit=False)
    with conn.cursor() as cur:  # prove it, do not assume it
        cur.execute("SELECT current_database(), current_setting('transaction_read_only')")
        dbname, ro = cur.fetchone()
    if ro != "on" or (dbname != APP_DATABASE and not os.environ.get("BATCH_ALLOW_OTHER_DB")):
        conn.close()
        raise RuntimeError(f"unexpected session (database={dbname}, read_only={ro}); stopping")
    return conn


def _clean(v: Any) -> Optional[str]:
    return None if v is None else (str(v).strip() or None)


def destination_readable(conn, table: str) -> bool:
    """Can this (read-only) session SELECT ``media_id`` from the table the loader fills? False when it does not exist yet (the
    schema update was not applied), the login has no SELECT right, or the column is missing. The session stays usable."""
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT media_id FROM {table} LIMIT 0")
        return True
    except Exception:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        return False


def iter_ir_jobs(conn, limit: Optional[int] = None, not_loaded: bool = False,
                 stats: Optional[Dict[str, int]] = None) -> Iterator[Dict[str, Any]]:
    """``not_loaded=True`` leaves out files already stored in ``Ir_54_OcrReports`` (``build`` checks the table is readable first)."""
    with conn.cursor(name="ir_manifest") as cur:  # server-side cursor: constant memory
        cur.itersize = 2000
        cur.execute(ir_sql(not_loaded) + (f" LIMIT {int(limit)}" if limit else ""))
        for r in cur:
            (media_id, category, report_id, path, crime_id, person_id, fir, ps, district, name, relative) = r
            path = fileserver.normalize_key(path)
            if not path:  # empty, or a disk path: not a MinIO object key
                if stats is not None:
                    stats["no_key"] = stats.get("no_key", 0) + 1
                continue
            yield {
                "job_id": media_id, "kind": "ir", "source_path": path,
                "meta": {"media_id": media_id, "category": category, "report_id": report_id, "crime_id": crime_id,
                         "person_id": person_id, "cctns_fir_num": _clean(fir), "cctns_ps_name": _clean(ps),
                         "cctns_district": _clean(district), "cctns_person_name": _clean(name),
                         "cctns_relative_name": _clean(relative)},
            }


def iter_cs_jobs(conn, limit: Optional[int] = None, not_loaded: bool = False,
                 stats: Optional[Dict[str, int]] = None) -> Iterator[Dict[str, Any]]:
    with conn.cursor(name="cs_manifest") as cur:
        cur.itersize = 2000
        cur.execute(cs_sql(not_loaded) + (f" LIMIT {int(limit)}" if limit else ""))
        for r in cur:
            (media_id, ptype, category, cs_id, path, crime_id, cs_no, court, cc_no, module, fir, ps, district) = r
            path = fileserver.normalize_key(path)
            if not path:
                if stats is not None:
                    stats["no_key"] = stats.get("no_key", 0) + 1
                continue
            yield {
                "job_id": media_id, "kind": "cs", "source_path": path,
                "meta": {"media_id": media_id, "parent_entity_type": ptype, "category": category,
                         "charge_sheet_id": cs_id, "crime_id": crime_id, "chargesheet_no": _clean(cs_no),
                         "court_name": _clean(court), "court_case_num": _clean(cc_no), "source_module": module,
                         "cctns_fir_num": _clean(fir), "cctns_ps_name": _clean(ps), "cctns_district": _clean(district)},
            }


def build(settings: BatchSettings, store, kinds=("ir", "cs"), limit: Optional[int] = None, conn=None,
          log: Optional[Callable[[str], None]] = None) -> Dict[str, int]:
    """Add the jobs that are not yet in the queue and not yet stored in the database. Existing jobs (and their results) are never
    touched. ``conn`` (a read-only connection) is for tests; by default one is opened and closed here."""
    own = conn is None
    conn = conn if conn is not None else connect_readonly(settings)
    added: Dict[str, int] = {}
    try:
        for kind, it, dest in (("ir", iter_ir_jobs, IR_DEST), ("cs", iter_cs_jobs, CS_DEST)):
            if kind not in kinds:
                continue
            not_loaded = destination_readable(conn, dest)
            if not not_loaded and log:
                log(f"note: {dest} cannot be read (schema update not applied yet, or no SELECT right): files that are already stored "
                    "are not left out of the queue (the loader still never stores one twice)")
            stats: Dict[str, int] = {}
            batch: List[Dict[str, Any]] = []
            n = 0
            for job in it(conn, limit, not_loaded=not_loaded, stats=stats):
                batch.append(job)
                if len(batch) >= 1000:
                    n += store.add_many(batch)
                    batch = []
            if batch:
                n += store.add_many(batch)
            added[kind] = n
            if stats.get("no_key") and log:
                log(f"{kind}: {stats['no_key']} file(s) not queued: the stored path is not a MinIO object key")
    finally:
        conn.rollback()
        if own:
            conn.close()
    return added
