"""Batch layer: reads every interrogation report and charge sheet listed in the DOPAMS database, runs them through the
two (unchanged) OCR services with many worker processes at once, and writes one result folder per file.

Nothing in here writes to the DOPAMS databases. The loader (``ocr_batch.loader``) is a separate, explicit step.
This package must stay importable from BOTH interpreters (IR host and the charge-sheet worker), so the modules that
workers import (config, fileserver, jobs, common, validate) use the standard library only.
"""

__version__ = "1.0.0"
