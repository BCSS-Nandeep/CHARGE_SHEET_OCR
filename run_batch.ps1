# Batch OCR of every interrogation report and charge sheet listed in the database. Windows.
# Originals are read from MinIO into memory (never downloaded to disk); with BATCH_AUTO_PERSIST=yes + BATCH_ALLOW_DB_WRITES=yes the
# workers also load their own results and store the IR photographs in MinIO. See ocr_batch\RUNBOOK.md.
#   .\run_batch.ps1 doctor [--deep]      check this machine first
#   .\run_batch.ps1 manifest [--limit N] queue the files that are not stored yet
#   .\run_batch.ps1 run                  process (resumable; Ctrl+C stops cleanly)
#   .\run_batch.ps1 status | report
#   .\run_batch.ps1 retry-failed [--stage ocr_persist|images_upload|...]   retry only the failed stage
# Uses the interpreter in $env:BATCH_PYTHON, else the CHARGE_SHEET_OCR environment, else .venv, else python on PATH.
param([Parameter(ValueFromRemainingArguments = $true)] $Rest)
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$candidates = @($env:BATCH_PYTHON,
                (Join-Path $here "vendor\charge_sheet_ocr\.venv\Scripts\python.exe"),
                (Join-Path (Split-Path -Parent $here) "CHARGE_SHEET_OCR\.venv\Scripts\python.exe"),
                (Join-Path $here ".venv\Scripts\python.exe"))
$py = $candidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if (-not $py) { $py = "python" }
Set-Location $here
& $py -m ocr_batch @Rest
exit $LASTEXITCODE
