"""Build the job list from the DOPAMS database. READ ONLY: every connection is opened as a read-only session and only
SELECT statements are issued. Needs psycopg2 (IR interpreter / runner only).

One job per file that the file server reports as ``VERIFIED_ACCESSIBLE``. Each job carries the CCTNS values of the same
crime / person, used afterwards to cross-check what the OCR read (they are never written back).
"""

from __future__ import annotations

from typing import Any, Dict, Iterator, List, Optional

from ocr_batch.config import BatchSettings

IR_SQL = """
SELECT DISTINCT ON (m.media_id)
       m.media_id, m.attachment_category, m.parent_entity_id AS report_id,
       COALESCE(NULLIF(BTRIM(m.resolved_relative_path), ''), NULLIF(BTRIM(m.source_local_path), '')) AS path,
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
ORDER BY m.media_id
"""

CS_SQL = """
SELECT DISTINCT ON (m.media_id)
       m.media_id, m.parent_entity_type, m.attachment_category, m.parent_entity_id AS charge_sheet_id,
       COALESCE(NULLIF(BTRIM(m.resolved_relative_path), ''), NULLIF(BTRIM(m.source_local_path), '')) AS path,
       u.crime_id, u.chargesheet_no, u.court_name, u.court_case_num, u.source_module,
       COALESCE(c.fir_num, cu.fir_num) AS fir_num, c.ps_name, c.district_name
FROM public.media_unified m
JOIN public.chargesheets_source s ON s.payload->>'charge_sheet_id' = m.parent_entity_id
JOIN public.chargesheets_unified u ON u.source_record_id = s.source_record_id
LEFT JOIN be_read.crime c ON c.crime_id = u.crime_id
LEFT JOIN public.crimes_unified cu ON cu.crime_id = u.crime_id
WHERE m.parent_entity_type IN ('chargesheet', 'court')
  AND m.availability_status::text = 'VERIFIED_ACCESSIBLE'
ORDER BY m.media_id
"""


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


def iter_ir_jobs(conn, limit: Optional[int] = None) -> Iterator[Dict[str, Any]]:
    with conn.cursor(name="ir_manifest") as cur:  # server-side cursor: constant memory
        cur.itersize = 2000
        cur.execute(IR_SQL + (f" LIMIT {int(limit)}" if limit else ""))
        for r in cur:
            (media_id, category, report_id, path, crime_id, person_id, fir, ps, district, name, relative) = r
            if not path:
                continue
            yield {
                "job_id": media_id, "kind": "ir", "source_path": path,
                "meta": {"media_id": media_id, "category": category, "report_id": report_id, "crime_id": crime_id,
                         "person_id": person_id, "cctns_fir_num": _clean(fir), "cctns_ps_name": _clean(ps),
                         "cctns_district": _clean(district), "cctns_person_name": _clean(name),
                         "cctns_relative_name": _clean(relative)},
            }


def iter_cs_jobs(conn, limit: Optional[int] = None) -> Iterator[Dict[str, Any]]:
    with conn.cursor(name="cs_manifest") as cur:
        cur.itersize = 2000
        cur.execute(CS_SQL + (f" LIMIT {int(limit)}" if limit else ""))
        for r in cur:
            (media_id, ptype, category, cs_id, path, crime_id, cs_no, court, cc_no, module, fir, ps, district) = r
            if not path:
                continue
            yield {
                "job_id": media_id, "kind": "cs", "source_path": path,
                "meta": {"media_id": media_id, "parent_entity_type": ptype, "category": category,
                         "charge_sheet_id": cs_id, "crime_id": crime_id, "chargesheet_no": _clean(cs_no),
                         "court_name": _clean(court), "court_case_num": _clean(cc_no), "source_module": module,
                         "cctns_fir_num": _clean(fir), "cctns_ps_name": _clean(ps), "cctns_district": _clean(district)},
            }


def build(settings: BatchSettings, store, kinds=("ir", "cs"), limit: Optional[int] = None) -> Dict[str, int]:
    """Add the jobs that are not yet in the queue. Existing jobs (and their results) are never touched."""
    conn = connect_readonly(settings)
    added: Dict[str, int] = {}
    try:
        for kind, it in (("ir", iter_ir_jobs), ("cs", iter_cs_jobs)):
            if kind not in kinds:
                continue
            batch: List[Dict[str, Any]] = []
            n = 0
            for job in it(conn, limit):
                batch.append(job)
                if len(batch) >= 1000:
                    n += store.add_many(batch)
                    batch = []
            if batch:
                n += store.add_many(batch)
            added[kind] = n
    finally:
        conn.rollback()
        conn.close()
    return added
