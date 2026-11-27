"""Batch layer: reads every interrogation report and charge sheet listed in the DOPAMS database straight from MinIO into memory
(nothing is downloaded to disk), runs them through the two (unchanged) OCR services with many worker processes at once, writes
one result folder per file and - when switched on - loads the results into the database and stores the IR photographs in MinIO.

Writing to the DOPAMS databases happens only through ``ocr_batch.apply`` (the loader), called by the workers
(``ocr_batch.persist``) with BATCH_AUTO_PERSIST=yes AND BATCH_ALLOW_DB_WRITES=yes, or by hand with ``apply ... --yes``.
This package must stay importable from BOTH interpreters (IR host and the charge-sheet worker), so the modules that
workers import (config, fileserver, jobs, stages, memdoc, common, validate) use the standard library only; boto3 and psycopg2 are
imported when first needed.
"""

__version__ = "2.0.0"
