"""The loader: writes OCR results into the IR-54 tables, the profile photo store and the charge-sheet OCR table.

DISABLED UNLESS YOU SWITCH IT ON. It runs in two ways, both behind ``BATCH_ALLOW_DB_WRITES=yes``, and it refuses any database but
``dopams_cctns_v2``:
* automatically, inside the workers (``ocr_batch.persist``), only while ``BATCH_AUTO_PERSIST=yes`` as well;
* by hand, for a backfill or a replay: ``python -m ocr_batch apply ... --yes``.
``python -m ocr_batch plan`` shows what it would do without writing anything. The functions here are the single place where the
business rules live; the automatic pipeline calls them unchanged.

What it does, per IR result (one transaction each; a failure rolls that one report back and the run continues):
* the same file (media id or SHA-256) is never loaded twice;
* the crime is found by crime number + police station, the accused by name (``plan.find_matches``);
* ONE matching IR-54 row   -> only its EMPTY columns are filled (``WHERE column is empty`` is part of every UPDATE, so a value a
  person typed a second ago is never overwritten); each fill is written to ``Ir_54_OcrFillAudit``;
* SEVERAL matching rows   -> nothing is written to IR-54 (flagged); NO match -> the report is stored for review and, only with
  ``--insert-new``, a new IR-54 row is inserted (created_by = 'ocr_batch');
* child rows (family, associates, previous cases, drugs, ...) are added only when that IR has none of that kind yet;
* the report itself (provenance, confidence, the full template JSON) goes to ``Ir_54_OcrReports``.
Charge sheets: one insert-only row per file in ``public.chargesheet_ocr``.
Photographs: every person image extracted from the IR is uploaded under ``uploads/IR_54_Documents/<case>/`` (MinIO PutObject +
HEAD, or the legacy Tomcat file API). **All media paths are kept as JSONB** on ``ir_db."Ir_54_OcrReports".images`` (array of
``{file, folder, viewUrl, sha256, store}``) — never as multiple ``Ir_54_uploaded_documents`` rows. At most one documents row is
touched: if ``photograph`` is empty it is filled with the first file and ``file_path`` with the folder; an existing photograph is
left alone. Same sha256 is not uploaded twice. Upload and database record are separate steps (``plan_image``, ``upload_image``,
``record_image``); ``store_image`` runs all three.
"""

from __future__ import annotations

import datetime
import json
import mimetypes
import os
import re
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ocr_batch import plan as P
from ocr_batch import validate as V

ALLOW_ENV = "BATCH_ALLOW_DB_WRITES"
ACTOR = "ocr_batch"
IR_REPORTS = 'ir_db."Ir_54_OcrReports"'
AUDIT = 'ir_db."Ir_54_OcrFillAudit"'
_EMPTY_WORDS = "('nan','n/a','na','-','--','nil','none','null')"


class WritesNotAllowed(RuntimeError):
    pass


def writes_allowed(settings=None) -> bool:
    """The kill switch: ``BATCH_ALLOW_DB_WRITES=yes`` in the process environment or in ``.env.batch``."""
    if os.environ.get(ALLOW_ENV, "").strip().lower() == "yes":
        return True
    return bool(getattr(settings, "allow_db_writes", False))


def connect_write(settings):
    """A write connection, only when every guard is satisfied."""
    import psycopg2

    from ocr_batch.manifest import APP_DATABASE

    if not writes_allowed(settings):
        raise WritesNotAllowed(f"database writes are off: set {ALLOW_ENV}=yes (and pass --yes) to allow them")
    if settings.pg_database != APP_DATABASE and not os.environ.get("BATCH_ALLOW_OTHER_DB"):
        raise WritesNotAllowed(f"refusing to write to '{settings.pg_database}': this layer works on '{APP_DATABASE}' only")
    if not (settings.write_pg_user and settings.write_pg_password and settings.pg_host):
        raise WritesNotAllowed("write login missing: set BATCH_WRITE_PG_USER / BATCH_WRITE_PG_PASSWORD (or the BATCH_PG_* ones)")
    conn = psycopg2.connect(host=settings.pg_host, port=settings.pg_port, dbname=settings.pg_database, user=settings.write_pg_user,
                            password=settings.write_pg_password, connect_timeout=15, application_name="ocr_batch_apply")
    conn.autocommit = False
    return conn


# ---------------------------------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------------------------------
def table_types(cur, schema: str, table: str) -> Dict[str, str]:
    cur.execute("SELECT column_name, data_type FROM information_schema.columns WHERE table_schema=%s AND table_name=%s", (schema, table))
    return dict(cur.fetchall())


def empty_cond(col: str, data_type: str) -> str:
    """SQL that is true when the stored value is a placeholder: NULL, blank, 'nan', 'N/A', '-', or a 1900-01-01 date."""
    if data_type == "date":
        return f'("{col}" IS NULL OR "{col}" = DATE \'1900-01-01\')'
    return f'("{col}" IS NULL OR btrim("{col}"::text) = \'\' OR lower(btrim("{col}"::text)) IN {_EMPTY_WORDS})'


def _key_cond(target: Dict[str, Any]) -> Tuple[str, List[Any]]:
    """Equality on the natural key (NULL-safe) used by the IR-54 child tables."""
    parts, args = [], []
    for h in ("District_Commissionerate", "Police_Station", "Cr_No", "Name_of_Accused"):
        parts.append(f'"{h}" IS NOT DISTINCT FROM %s')
        args.append(target.get(h))
    return " AND ".join(parts), args


def _norm_cr(text: Any) -> Optional[str]:
    return V.fir_key(text)


def case_folder(target: Dict[str, Any]) -> str:
    """'<District>-<Police Station>-<number>-<year>-<Name>' as the IR-54 documents folders are named."""
    cr = _norm_cr(target.get("Cr_No")) or str(target.get("Cr_No") or "").replace("/", "-")
    parts = [target.get("District_Commissionerate"), target.get("Police_Station"), cr.replace("/", "-"), target.get("Name_of_Accused")]
    name = "-".join(str(p).strip() for p in parts if p)
    return re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", name).strip()[:180]


def _insert(cur, table: str, values: Dict[str, Any], types: Dict[str, str]) -> None:
    cols = [c for c in values if c in types and values[c] not in (None, "")]
    if not cols:
        return
    col_sql = ", ".join('"' + c + '"' for c in cols)
    cur.execute(f"INSERT INTO {table} ({col_sql}) VALUES ({', '.join(['%s'] * len(cols))})", [values[c] for c in cols])


# ---------------------------------------------------------------------------------------------------------------------
# IR reports
# ---------------------------------------------------------------------------------------------------------------------
def load_ir(conn, result: Dict[str, Any], insert_new: bool = False) -> Dict[str, Any]:
    """Load ONE IR result in one transaction. Returns a small summary (no personal data)."""
    from ocr_batch import irmap
    from ocr_batch import template_cols as T

    cur = conn.cursor()
    meta = result.get("meta") or {}
    media_id = meta.get("media_id") or result.get("job_id")
    sha = (result.get("source") or {}).get("sha256")
    std = result.get("standard_ir") or {}
    if "ocr_values" not in (result.get("ir54") or {}) and std:  # written by an older mapper: map again from the template
        result["ir54"] = irmap.to_ir54(std, meta)
    ir54 = result.get("ir54") or {}

    cur.execute(f"SELECT report_id FROM {IR_REPORTS} WHERE media_id = %s OR source_sha256 = %s", (media_id, sha))
    if cur.fetchone():
        conn.rollback()
        return {"status": "already_loaded"}

    # Hard IR gate: a non-Annexure-11 document tagged as interrogation report. Record provenance only —
    # never fill ir_54_data / child tables from it (that would write wrong-form text into accused fields).
    from ocr_batch.ir_rules import is_wrong_document

    gated = ((result.get("processing") or {}).get("gate") == "wrong_document_type"
             or is_wrong_document(std)
             or is_wrong_document((result.get("validation") or {}).get("review_flags")))

    target: Optional[Dict[str, Any]] = None   # the IR-54 row this report belongs to
    filled: List[str] = []
    if gated:
        action = "rejected_wrong_document_type"
    else:
        main_types = table_types(cur, "ir_db", "ir_54_data")
        cr_key = V.fir_key(meta.get("cctns_fir_num")) or V.fir_key((ir54.get("ocr_values") or {}).get("Cr_No"))
        rows = P.fetch_rows(cur, cr_key, with_ctid=True) if cr_key else []
        d = P.decide(result, rows, list(main_types), include_row=True)
        action = d["action"]
        row = d.pop("_row", None)

        if row is not None:                        # exactly one existing row
            target = {h: row.get(h) for h in P.HEADER_FOR_TARGET}
            cols = [c for c in d.get("fills", {}) if c in main_types]   # a column the schema update has not added yet is skipped
            if cols:
                # lock the row ONCE and test every candidate column for emptiness under that lock, then update them in ONE statement
                # (every UPDATE gives a row a new physical address, so the row cannot be re-addressed column by column).
                probe = ", ".join(f'{empty_cond(c, main_types[c])} AS "e{i}", "{c}"::text AS "v{i}"' for i, c in enumerate(cols))
                cur.execute(f"SELECT {probe} FROM ir_db.ir_54_data WHERE ctid = %s::tid FOR UPDATE", (row["_ctid"],))
                locked = cur.fetchone()
                if locked is None:                 # the row was changed by someone between reading and locking: write nothing to it
                    action = "row_changed_skipped"
                else:
                    to_fill = [(c, locked[2 * i + 1], d["fills"][c]) for i, c in enumerate(cols) if locked[2 * i]]
                    if to_fill:
                        sets = ", ".join(f'"{c}" = %s' for c, _o, _n in to_fill)
                        cur.execute(f"UPDATE ir_db.ir_54_data SET {sets} WHERE ctid = %s::tid", [n for _c, _o, n in to_fill] + [row["_ctid"]])
                        for col, old, new in to_fill:
                            filled.append(col)
                            cur.execute(f"INSERT INTO {AUDIT} (report_id, target_table, target_row, column_name, old_value, new_value, source) "
                                        "VALUES (NULL, 'ir_db.ir_54_data', %s, %s, %s, %s, %s)",
                                        (json.dumps(target, default=str), col, old, str(new), f"{ACTOR}:{media_id}"))
        elif action == "stage_new" and insert_new:
            prop, _extra = P.proposal_of(result)
            values = {**(ir54.get("main") or {}), **{k: v for k, v in prop.items() if k not in (ir54.get("main") or {})}}
            values.update({"created_by": ACTOR, "created_at": datetime.datetime.now()})
            _insert(cur, "ir_db.ir_54_data", values, main_types)
            target = {h: values.get(h) for h in P.HEADER_FOR_TARGET}
            action = "inserted_new"

    # the report itself
    cur.execute(
        f"""INSERT INTO {IR_REPORTS} (media_id, source_sha256, interrogation_report_id, crime_id, person_id, "IR_of_Accused",
              "District_Commissionerate", "Police_Station", "Cr_No", "Name_of_Accused", confidence, ir54_action, cross_check,
              review_flags, template_json, raw_text, pipeline)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING report_id""",
        (media_id, sha, meta.get("report_id"), meta.get("crime_id"), meta.get("person_id"),
         (target or {}).get("IR_of_Accused"), (target or {}).get("District_Commissionerate"), (target or {}).get("Police_Station"),
         (target or {}).get("Cr_No"), (target or {}).get("Name_of_Accused"),
         ("low" if gated else (result.get("validation") or {}).get("confidence")), action,
         json.dumps((result.get("validation") or {}).get("checks")), json.dumps((result.get("validation") or {}).get("review_flags")),
         json.dumps(std), (result.get("raw") or {}).get("text"),
         (result.get("processing") or {}).get("pipeline") or ("ir_gate_wrong_document_type" if gated else None)))
    report_id = cur.fetchone()[0]
    if filled:
        cur.execute(f"UPDATE {AUDIT} SET report_id = %s WHERE report_id IS NULL AND source = %s", (report_id, f"{ACTOR}:{media_id}"))

    # child tables: only when that IR has none of that kind yet (never for gated non-IR docs)
    added: Dict[str, int] = {}
    if (not gated) and target is not None and std:
        kc, kargs = _key_cond(target)
        child_sets: Dict[str, List[Dict[str, Any]]] = dict(T.child_rows(std))
        ch = ir54.get("children") or {}
        if ch.get("social_media"):
            child_sets["Ir_54_socialmedia"] = [dict(r) for r in ch["social_media"]]
        passport = (ir54.get("ocr_values") or {}).get("Passport_No")
        if passport:
            child_sets["Ir_54_passport"] = [{"Passport_No": passport}]
        for table, recs in child_sets.items():
            types = table_types(cur, "ir_db", table)
            if not types:
                continue                      # the schema update has not been applied for this table
            cur.execute(f'SELECT 1 FROM ir_db."{table}" WHERE {kc} LIMIT 1', kargs)
            if cur.fetchone():
                continue                      # the IR already has rows of this kind: leave them
            for n, rec in enumerate(recs, start=1):
                vals = {**{h: target.get(h) for h in P.HEADER_FOR_TARGET}, "row_no": n, **rec, "created_by": ACTOR,
                        "created_at": datetime.datetime.now()}
                _insert(cur, f'ir_db."{table}"', vals, types)
            added[table] = len(recs)
            cur.execute(f"INSERT INTO {AUDIT} (report_id, target_table, target_row, column_name, old_value, new_value, source) "
                        "VALUES (%s, %s, %s, '*rows*', NULL, %s, %s)",
                        (report_id, f"ir_db.{table}", json.dumps(target, default=str), str(len(recs)), f"{ACTOR}:{media_id}"))
    conn.commit()
    return {"status": "loaded", "action": action, "filled_columns": filled, "child_rows_added": added, "report_id": report_id}


# ---------------------------------------------------------------------------------------------------------------------
# charge sheets
# ---------------------------------------------------------------------------------------------------------------------
def load_chargesheet(conn, result: Dict[str, Any]) -> Dict[str, Any]:
    """One insert-only row per charge sheet OCR (a file already stored is skipped)."""
    from ocr_batch.cs_keys import extract_keys

    cur = conn.cursor()
    meta = result.get("meta") or {}
    payload = (result.get("ocr") or {}).get("payload") or {}
    raw_text = (result.get("raw") or {}).get("text") or ""
    if not raw_text.strip():
        return {"status": "skipped_no_text"}
    keys = (result.get("keys") or {}).get("keys") or extract_keys(payload.get("fields", []), raw_text)["keys"]
    pr = result.get("processing") or {}
    cur.execute(
        """INSERT INTO public.chargesheet_ocr (media_id, source_sha256, charge_sheet_id, crime_id, cr_no, police_station, pages,
             pages_ocr, status, keys, cctns_values_found, fields, raw_text, pipeline)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
        (meta.get("media_id") or result.get("job_id"), (result.get("source") or {}).get("sha256"), meta.get("charge_sheet_id"),
         meta.get("crime_id"), V.fir_key(meta.get("cctns_fir_num")) or V.fir_key(keys.get("cr_no")),
         meta.get("cctns_ps_name") or keys.get("police_station"), pr.get("pages"), pr.get("pages_ocr"), pr.get("status"),
         json.dumps(keys), json.dumps((result.get("validation") or {}).get("cctns_values_found_in_text")),
         json.dumps(payload.get("fields", [])), raw_text, pr.get("pipeline")))
    inserted = cur.rowcount == 1
    conn.commit()
    return {"status": "stored" if inserted else "already_loaded"}


# ---------------------------------------------------------------------------------------------------------------------
# photographs
# ---------------------------------------------------------------------------------------------------------------------
def tomcat_upload(upload_url: str, folder: str, filename: str, data: bytes, timeout: float = 60.0) -> Dict[str, Any]:
    """POST multipart (folder, file) to the Tomcat file API, exactly as the backend's uploadToTomcatApi does."""
    boundary = "----ocrbatch" + uuid.uuid4().hex
    ctype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    body = b"".join([
        f'--{boundary}\r\nContent-Disposition: form-data; name="folder"\r\n\r\n{folder}\r\n'.encode("utf-8"),
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\nContent-Type: {ctype}\r\n\r\n'.encode("utf-8"),
        data, f"\r\n--{boundary}--\r\n".encode("utf-8")])
    req = urllib.request.Request(upload_url, data=body, method="POST",
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}", "Content-Length": str(len(body))})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:   # the API answers errors (e.g. "file already exists") with a JSON body
        try:
            return json.loads(exc.read().decode("utf-8") or "{}")
        except ValueError:
            return {"error": f"HTTP {exc.code}"}


def minio_uploader(store) -> Callable[..., Dict[str, Any]]:
    """An uploader with the same call shape as ``tomcat_upload`` (the first argument, the Tomcat URL, is ignored) that
    stores the photograph in MinIO: PutObject, then HEAD to confirm; an identical object already there counts as stored.

    ``viewUrl`` is the object key (relative, as ``media_unified.resolved_relative_path`` is for every other file) and
    ``fileUrl`` the URL the backend builds from it (``FILE_SERVER_BASE_URL`` + key)."""
    from ocr_batch.fileserver import FileServerError

    def upload(_url: str, folder: str, filename: str, data: bytes, timeout: float = 60.0) -> Dict[str, Any]:
        key = f"{folder}/{filename}"
        try:
            done = store.put_bytes(key, data, mimetypes.guess_type(filename)[0] or "application/octet-stream")
        except FileServerError as exc:
            return {"error": exc.code or "upload_failed", "message": str(exc), "retryable": exc.retryable}
        url = store.object_url(key)
        return {"fileName": filename, "viewUrl": key, "downloadUrl": url, "fileUrl": url, "store": "minio",
                "already_present": done.get("already_present", False), "etag": done.get("etag"), "size": done.get("size")}

    return upload


def resolve_uploader(settings, uploader=None):
    """(callable, label) for the photograph upload: the caller's own, else MinIO when its upload key is set, else the legacy
    Tomcat file API when its URL is set, else (None, '')."""
    if uploader is not None:
        return uploader, "custom"
    if settings.configured_for_uploads:
        from ocr_batch import fileserver

        return minio_uploader(fileserver.open_store(settings, True)), "minio"
    if settings.tomcat_upload_url:
        return tomcat_upload, "tomcat"
    return None, ""


def _recorded_image_shas(images_json: Any) -> set:
    """sha256 values already noted on ``Ir_54_OcrReports.images`` (skip re-upload of the same bytes)."""
    out = set()
    if isinstance(images_json, str):
        try:
            images_json = json.loads(images_json)
        except ValueError:
            return out
    for entry in images_json or []:
        if isinstance(entry, dict) and entry.get("sha256"):
            out.add(entry["sha256"])
    return out


def _photo_filename(folder_case: str, img: Dict[str, Any], index: int, total: int) -> str:
    ext = Path(img.get("name") or "").suffix.lower() or ".jpg"
    if total == 1:
        return f"photograph-{folder_case}{ext}"
    return f"photograph-{folder_case}-{index:02d}{ext}"


def plan_image(conn, result: Dict[str, Any], result_dir: Path) -> Dict[str, Any]:
    """Read-only first step: which person images still need storing, and where they go.

    ``status`` is ``ready`` (one or more items) or ``no_image`` / ``skipped_no_ir54_row`` / ``already_stored`` / ``failed``.
    Existing rows in ``Ir_54_uploaded_documents`` do **not** block new photos; only a sha256 already on the OCR report is skipped.
    The transaction is closed before returning (nothing is held open while files upload)."""
    cur = conn.cursor()
    meta = result.get("meta") or {}
    media_id = meta.get("media_id") or result.get("job_id")
    saved = (result.get("images") or {}).get("saved") or []
    if not saved:
        return {"status": "no_image"}
    cur.execute(f'SELECT report_id, "IR_of_Accused", "District_Commissionerate", "Police_Station", "Cr_No", "Name_of_Accused", person_id, images '
                f"FROM {IR_REPORTS} WHERE media_id = %s", (media_id,))
    rep = cur.fetchone()
    if not rep or not rep[5]:
        conn.rollback()
        return {"status": "skipped_no_ir54_row"}            # the report was not tied to an IR-54 row: no folder to put it in
    report_id, ir_name, dist, ps, cr, name, person_id, images = rep
    conn.rollback()
    target = {"IR_of_Accused": ir_name, "District_Commissionerate": dist, "Police_Station": ps, "Cr_No": cr, "Name_of_Accused": name}
    recorded = _recorded_image_shas(images)
    folder_case = case_folder(target)
    folder = f"uploads/IR_54_Documents/{folder_case}"
    img_dir = result_dir / (result.get("images") or {}).get("dir", "images")
    pending = [img for img in saved if not (img.get("sha256") and img["sha256"] in recorded)]
    if not pending:
        return {"status": "already_stored"}
    items: List[Dict[str, Any]] = []
    total = len(pending)
    for i, img in enumerate(pending, start=1):
        src = img_dir / img["name"]
        if not src.is_file():
            return {"status": "failed", "detail": "image file missing", "retryable": False}
        items.append({"img": img, "src": src, "filename": _photo_filename(folder_case, img, i, total)})
    first = items[0]
    return {"status": "ready", "report_id": report_id, "person_id": person_id, "target": target, "folder": folder,
            "items": items, "img": first["img"], "src": first["src"], "filename": first["filename"]}


def upload_image(plan: Dict[str, Any], settings, uploader=None) -> Dict[str, Any]:
    """Second step: PutObject (or Tomcat) for every planned image. Returns ``{"uploads": [...]}`` or
    ``{"error", "message", "retryable"}``. Touches no database."""
    up, _label = resolve_uploader(settings, uploader)
    if up is None:
        return {"error": "no_target", "message": "no photograph upload target: set MINIO_UPLOAD_ACCESS_KEY / MINIO_UPLOAD_SECRET_KEY "
                "(or the legacy TOMCAT_FILE_UPLOAD_URL)", "retryable": False}
    items = plan.get("items")
    if not items and plan.get("src") is not None:
        items = [{"img": plan.get("img") or {}, "src": plan["src"], "filename": plan["filename"]}]
    if not items:
        return {"error": "no_file", "message": "image file missing", "retryable": False}
    uploads: List[Dict[str, Any]] = []
    for it in items:
        try:
            data = it["src"].read_bytes()
        except OSError:
            return {"error": "no_file", "message": "image file missing", "retryable": False}
        try:
            resp = up(settings.tomcat_upload_url, plan["folder"], it["filename"], data)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:  # the legacy Tomcat API raises instead of answering
            return {"error": "network", "message": f"upload failed: {type(exc).__name__}", "retryable": True}
        if resp.get("error") or not resp.get("viewUrl"):
            return {"error": resp.get("error") or "no_view_url", "retryable": bool(resp.get("retryable", False)),
                    "message": str(resp.get("message") or resp.get("error") or "no viewUrl in reply")[:160]}
        keep = {k: resp.get(k) for k in ("fileName", "viewUrl", "downloadUrl", "fileUrl", "store", "already_present", "etag", "size")}
        uploads.append({"filename": it["filename"], "img": it.get("img") or {}, "resp": keep})
    return {"uploads": uploads}


def record_image(conn, result: Dict[str, Any], plan: Dict[str, Any], resp: Dict[str, Any], settings) -> Dict[str, Any]:
    """Third step, one transaction: append every uploaded path to ``Ir_54_OcrReports.images`` (JSONB) and, at most once, fill
    an empty ``Ir_54_uploaded_documents.photograph`` with the first file. Never creates one documents row per image."""
    cur = conn.cursor()
    target, report_id, folder = plan["target"], plan["report_id"], plan["folder"]
    if resp.get("uploads"):
        uploads = resp["uploads"]
    else:  # single-reply shape from an older caller / saved state
        uploads = [{"filename": plan.get("filename"), "img": plan.get("img") or {}, "resp": resp}]
    entries: List[Dict[str, Any]] = []
    for u in uploads:
        stored_name = (u.get("resp") or {}).get("fileName") or u.get("filename")
        entry = {"sha256": (u.get("img") or {}).get("sha256"), "file": stored_name, "folder": folder,
                 "path": f"{folder}/{stored_name}", "viewUrl": (u.get("resp") or {}).get("viewUrl")}
        if (u.get("resp") or {}).get("store"):
            entry["store"] = u["resp"]["store"]
        entries.append(entry)
    if not entries:
        conn.rollback()
        return {"status": "no_image"}

    # single documents row: fill empty photograph with the first file only; never insert extra rows for more pics
    first_name = entries[0]["file"]
    kc, kargs = _key_cond(target)
    cur.execute(f'UPDATE ir_db."Ir_54_uploaded_documents" SET photograph = %s, file_path = coalesce(nullif(btrim(file_path), \'\'), %s) '
                f"WHERE {kc} AND nullif(btrim(photograph), '') IS NULL", [first_name, folder] + kargs)
    if cur.rowcount == 0:
        cur.execute(f'SELECT 1 FROM ir_db."Ir_54_uploaded_documents" WHERE {kc} LIMIT 1', kargs)
        if not cur.fetchone():
            types = table_types(cur, "ir_db", "Ir_54_uploaded_documents")
            _insert(cur, 'ir_db."Ir_54_uploaded_documents"', {**target, "photograph": first_name, "file_path": folder,
                                                               "created_by": ACTOR, "created_at": datetime.datetime.now()}, types)

    cur.execute(f"UPDATE {IR_REPORTS} SET images = coalesce(images, '[]'::jsonb) || %s::jsonb WHERE report_id = %s",
                (json.dumps(entries), report_id))
    conn.commit()
    return {"status": "stored", "folder": folder, "count": len(entries)}


def store_image(conn, result: Dict[str, Any], result_dir: Path, settings, uploader=None) -> Dict[str, Any]:
    """Store every new person photograph; paths go to ``Ir_54_OcrReports.images`` JSONB (plan -> upload -> record)."""
    plan = plan_image(conn, result, result_dir)
    if plan["status"] != "ready":
        return {k: v for k, v in plan.items() if k in ("status", "detail")}
    resp = upload_image(plan, settings, uploader)
    if resp.get("error"):
        return {"status": "failed", "detail": resp["message"][:120]}
    return record_image(conn, result, plan, resp, settings)


# ---------------------------------------------------------------------------------------------------------------------
# command line
# ---------------------------------------------------------------------------------------------------------------------
def apply_schema(conn, sql_path: Path) -> None:
    cur = conn.cursor()
    cur.execute(sql_path.read_text(encoding="utf-8"))
    conn.commit()


def run(settings, what: str, limit: Optional[int], insert_new: bool) -> int:
    import collections
    import glob

    conn = connect_write(settings)
    counts: Dict[str, collections.Counter] = {"ir": collections.Counter(), "cs": collections.Counter(), "images": collections.Counter()}
    try:
        if what in ("ir", "all", "images"):
            paths = sorted(glob.glob(str(settings.output_dir / "ir" / "**" / "result.json"), recursive=True))[: limit or None]
            for p in paths:
                result = json.load(open(p, encoding="utf-8"))
                try:
                    if what in ("ir", "all"):
                        counts["ir"][load_ir(conn, result, insert_new).get("action") or "already_loaded"] += 1
                    if what in ("images", "all"):
                        counts["images"][store_image(conn, result, Path(p).parent, settings)["status"]] += 1
                except Exception as exc:  # noqa: BLE001 - one bad report must not stop the run
                    conn.rollback()
                    counts["ir" if what != "images" else "images"][f"error:{type(exc).__name__}"] += 1
        if what in ("cs", "all"):
            paths = sorted(glob.glob(str(settings.output_dir / "cs" / "**" / "result.json"), recursive=True))[: limit or None]
            for p in paths:
                result = json.load(open(p, encoding="utf-8"))
                try:
                    counts["cs"][load_chargesheet(conn, result)["status"]] += 1
                except Exception as exc:  # noqa: BLE001
                    conn.rollback()
                    counts["cs"][f"error:{type(exc).__name__}"] += 1
    finally:
        conn.close()
    print(json.dumps({k: dict(v) for k, v in counts.items() if v}, indent=2))
    return 0
