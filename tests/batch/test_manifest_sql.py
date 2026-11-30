"""Discovery: which files are queued, and from which column (the SQL itself runs against PostgreSQL in test_e2e_minio_to_database)."""

import re

from ocr_batch import manifest


def _squash(sql: str) -> str:
    return re.sub(r"\s+", " ", sql)


def test_the_source_is_the_minio_key_and_never_a_disk_path():
    for sql in (manifest.ir_sql(True), manifest.ir_sql(False), manifest.cs_sql(True), manifest.cs_sql(False)):
        flat = _squash(sql)
        assert "NULLIF(BTRIM(m.resolved_relative_path), '') AS path" in flat
        assert "source_local_path" not in sql                                      # a local / NFS path is not an object key
        assert "AND NULLIF(BTRIM(m.resolved_relative_path), '') IS NOT NULL" in flat   # so LIMIT counts usable rows only
        assert "m.availability_status::text = 'VERIFIED_ACCESSIBLE'" in flat


def test_files_already_stored_are_left_out_by_anti_join_on_the_destination_tables():
    assert 'NOT EXISTS (SELECT 1 FROM ir_db."Ir_54_OcrReports" r WHERE r.media_id = m.media_id::text)' in _squash(manifest.ir_sql(True))
    assert "NOT EXISTS (SELECT 1 FROM public.chargesheet_ocr r WHERE r.media_id = m.media_id::text)" in _squash(manifest.cs_sql(True))
    assert "NOT EXISTS" not in manifest.ir_sql(False) and "NOT EXISTS" not in manifest.cs_sql(False)
    assert manifest.IR_SQL == manifest.ir_sql(True) and manifest.CS_SQL == manifest.cs_sql(True)
    assert manifest.ir_sql(True).rstrip().endswith("ORDER BY m.media_id") and "%" not in manifest.ir_sql(True)
    assert manifest.cs_sql(True).rstrip().endswith("ORDER BY media_id") and "%" not in manifest.cs_sql(True)


def test_the_selection_rules_of_the_two_kinds_are_unchanged():
    ir, cs = _squash(manifest.ir_sql()).strip(), _squash(manifest.cs_sql()).strip()
    assert "m.attachment_category = 'interrogation/INTERROGATION_REPORT'" in ir and "JOIN public.interrogation_unified iu" in ir
    assert "m.parent_entity_type = 'chargesheet'" in cs and "JOIN public.chargesheets_unified u" in cs
    assert "m.parent_entity_type = 'court'" in cs and "m.attachment_category = 'COURT'" in cs
    assert "parent_crime_id" in cs  # court media links through crime id, not chargesheets_source
    assert ir.startswith("SELECT DISTINCT ON (m.media_id)") and cs.startswith("SELECT DISTINCT ON (media_id)")
