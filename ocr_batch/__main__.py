"""Command line:  python -m ocr_batch <command>

Normal operation is three commands:  doctor --deep  ->  manifest  ->  run.  The originals are read from MinIO straight into
memory (nothing is downloaded to disk); with BATCH_AUTO_PERSIST=yes and BATCH_ALLOW_DB_WRITES=yes the workers also load their
own results into the database and store the IR photographs in MinIO. No separate ``apply`` step is needed.

  doctor [--deep]                           check a new machine before the first run (read-only; --deep reads one file per type from MinIO)
  manifest [--kind ir|cs|all] [--limit N]   queue the files that are not stored yet (read-only DB access)
  run [--ir-workers N] [--cs-workers N]     process both queues at the same time (fetch -> OCR -> load -> photographs)
  status                                    counts, speed and an estimate of the time left
  report                                    outcome counts, per-stage counts, IR confidence levels, charge-sheet cross-check rate
  retry-failed [--kind ir|cs] [--stage S] [--include-pending]
                                            put failed jobs back; only the failed stage (and what depends on it) runs again.
                                            S = fetch|ocr|ocr_persist|images_extract|images_upload|images_db
  add-local --kind ir|cs --dir PATH         queue PDF/DOCX files from a folder (to try the pipeline; these are never written to a database)
  schema [--out FILE]                       the SQL for the IR-template tables (review file; applies nothing)
  plan [--limit N] [--out FILE]             DRY RUN: for every IR result, what would be filled / flagged / staged (read-only; writes nothing)
  apply-schema --yes                        apply ocr_batch/sql/ir54_template_schema.sql (needs BATCH_ALLOW_DB_WRITES=yes)
  apply --what ir|cs|images|all [--insert-new] --yes   backfill / replay result.json files by hand (needs BATCH_ALLOW_DB_WRITES=yes)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ocr_batch import runner, stages
from ocr_batch.config import load_settings
from ocr_batch.jobs import JobStore


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ocr_batch")
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("manifest")
    m.add_argument("--kind", choices=["ir", "cs", "all"], default="all")
    m.add_argument("--limit", type=int, default=None)
    a = sub.add_parser("add-local")
    a.add_argument("--kind", choices=["ir", "cs"], required=True)
    a.add_argument("--dir", required=True)
    r = sub.add_parser("run")
    r.add_argument("--ir-workers", type=int, default=None)
    r.add_argument("--cs-workers", type=int, default=None)
    sub.add_parser("status")
    sub.add_parser("report")
    sc = sub.add_parser("schema")
    sc.add_argument("--out", help="write the SQL to this file (UTF-8, no BOM) instead of printing it")
    ap_ = sub.add_parser("apply")
    ap_.add_argument("--what", choices=["ir", "cs", "images", "all"], required=True)
    ap_.add_argument("--limit", type=int, default=None)
    ap_.add_argument("--insert-new", action="store_true", help="also insert IR-54 rows for reports that match no existing row")
    ap_.add_argument("--yes", action="store_true", help="really write (also needs BATCH_ALLOW_DB_WRITES=yes)")
    asch = sub.add_parser("apply-schema")
    asch.add_argument("--yes", action="store_true", help="really write (also needs BATCH_ALLOW_DB_WRITES=yes)")
    pl = sub.add_parser("plan")
    pl.add_argument("--limit", type=int, default=None)
    pl.add_argument("--out", default=None, help="plan file (JSON lines); default <data dir>/ir54_plan.jsonl")
    dr = sub.add_parser("doctor")
    dr.add_argument("--deep", action="store_true", help="also read one IR and one charge sheet from MinIO (into memory) and check no file was written")
    rf = sub.add_parser("retry-failed")
    rf.add_argument("--kind", choices=["ir", "cs"], default=None)
    rf.add_argument("--stage", choices=list(stages.STAGES), default=None,
                    help="only jobs in which this stage failed; that stage (and the ones derived from it) runs again")
    rf.add_argument("--include-pending", action="store_true",
                    help="with --stage: also jobs whose OCR is done but that stage never ran (e.g. results made before BATCH_AUTO_PERSIST was on)")
    args = ap.parse_args(argv)

    settings = load_settings()
    store = JobStore(settings.jobs_db)
    if args.cmd == "manifest":
        from ocr_batch import manifest

        kinds = ("ir", "cs") if args.kind == "all" else (args.kind,)
        print(json.dumps({"added": manifest.build(settings, store, kinds, args.limit, log=lambda m: print(m, file=sys.stderr))}))
    elif args.cmd == "add-local":
        print(json.dumps({"added": runner.add_local(store, args.kind, Path(args.dir))}))
    elif args.cmd == "run":
        runner.run(settings, args.ir_workers if args.ir_workers is not None else settings.ir_workers,
                   args.cs_workers if args.cs_workers is not None else settings.cs_workers)
    elif args.cmd == "status":
        print(runner.status_line(store) or "no jobs queued")
    elif args.cmd == "report":
        print(json.dumps(runner.report(store), indent=2))
    elif args.cmd == "schema":
        from ocr_batch import schema_gen  # needs the IR interpreter (imports app.ir_standard); prints SQL, touches no database

        sql = schema_gen.generate_sql()
        if args.out:
            Path(args.out).write_bytes(sql.encode("utf-8"))
        else:
            sys.stdout.write(sql)
    elif args.cmd == "plan":
        from ocr_batch import plan

        return plan.main(settings, args.limit, args.out)
    elif args.cmd in ("apply", "apply-schema"):
        from ocr_batch import apply as loader

        if not args.yes:
            print("NOTHING DONE. This writes to the database. Run `plan` to see what it would do; to really write pass --yes and set "
                  f"{loader.ALLOW_ENV}=yes.")
            return 2
        try:
            if args.cmd == "apply-schema":
                conn = loader.connect_write(settings)
                try:
                    loader.apply_schema(conn, Path(__file__).parent / "sql" / "ir54_template_schema.sql")
                finally:
                    conn.close()
                print("schema applied")
                return 0
            return loader.run(settings, args.what, args.limit, args.insert_new)
        except loader.WritesNotAllowed as exc:
            print(f"NOTHING DONE: {exc}")
            return 2
    elif args.cmd == "doctor":
        from ocr_batch import doctor

        return doctor.run(settings, deep=args.deep)
    elif args.cmd == "retry-failed":
        if args.include_pending and not args.stage:
            print("--include-pending needs --stage")
            return 2
        print(json.dumps({"requeued": store.requeue_failed(args.kind, args.stage, args.include_pending)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
