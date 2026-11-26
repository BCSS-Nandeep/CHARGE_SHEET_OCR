from ocr_batch import doctor
from ocr_batch.config import load_settings


def test_worker_suggestion_follows_cpu_and_ram():
    assert doctor.suggest_workers(28, 32) == (2, 4)    # the test PC (28 logical CPUs): 4 OCR workers were the fastest
    assert doctor.suggest_workers(4, 7) == (2, 1)       # a small server: one OCR worker
    assert doctor.suggest_workers(64, 8) == (2, 4)      # RAM-bound: (8-2)/1.5 = 4
    assert doctor.suggest_workers(16, None) == (2, 2)   # RAM unknown: CPU decides


def test_doctor_reports_missing_interpreters_and_keys_without_touching_a_database(tmp_path):
    s = load_settings({"BATCH_DATA_DIR": str(tmp_path / "d"), "BATCH_OUTPUT_DIR": str(tmp_path / "o"),
                       "BATCH_IR_PYTHON": str(tmp_path / "no_such_python"), "CS_WORKER_PYTHON": str(tmp_path / "no_such_python")})
    lines = []
    code = doctor.run(s, deep=False, log=lines.append)
    text = "\n".join(lines)
    assert code == 1 and "NOT READY" in text
    assert "[FAIL] IR worker interpreter" in text and "[FAIL] charge-sheet worker interpreter" in text
    assert "[FAIL] database" in text  # no credentials configured: it refuses before connecting anywhere
    assert "[FAIL] file server key" in text
    assert (tmp_path / "d").is_dir() and not (tmp_path / "d" / ".write_test").exists()  # cleaned its probe file
