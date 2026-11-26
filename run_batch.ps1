# Batch OCR of every interrogation report and charge sheet listed in the database (read-only). Windows.
#   .\run_batch.ps1 doctor [--deep]      check this machine first
#   .\run_batch.ps1 manifest [--limit N] queue the files
#   .\run_batch.ps1 run                  process (resumable; Ctrl+C stops cleanly)
#   .\run_batch.ps1 status | report | retry-failed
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
