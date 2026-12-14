"""Format checks and CCTNS cross-checks of the batch layer (synthetic values only)."""

from datetime import date

from ocr_batch import validate as V


def _valid_aadhaar(prefix11: str) -> str:
    for d in "0123456789":
        if V.aadhaar_valid(prefix11 + d):
            return prefix11 + d
    raise AssertionError("no check digit found")


def test_aadhaar_check_digit_and_normalisation():
    good = _valid_aadhaar("23456789012")
    assert V.aadhaar_valid(good)
    wrong = good[:-1] + str((int(good[-1]) + 1) % 10)
    assert not V.aadhaar_valid(wrong)
    spaced = f"{good[:4]} {good[4:8]}-{good[8:]}"
    assert V.normalize_aadhaar(f"Aadhar No {spaced}") == good
    assert V.normalize_aadhaar("Aadhar 1234 5678 9012") is None  # leading 1 / bad check digit
    assert V.normalize_aadhaar("") is None


def test_mobile_pan_and_dates():
    assert V.normalize_mobiles("9876543210, +91 98765 43211 and 98765432109") == ["9876543210", "9876543211"]
    assert V.normalize_mobiles("1234567890") == []  # must start 6-9
    assert V.normalize_pan("pan: abcde1234f") == "ABCDE1234F"
    assert V.normalize_pan("ABCD12345") is None
    assert V.parse_date("17.09.2025") == date(2025, 9, 17)
    assert V.parse_date("1900-01-01") is None  # placeholder date
    assert V.parse_date("not a date") is None


def test_placeholders_and_excel_damage_are_empty():
    for v in (None, "", " ", "nan", "N/A", "-", "--", "Nil", "1900-01-01", date(1900, 1, 1)):
        assert V.is_empty(v), v
    assert not V.is_empty("Hyderabad")
    assert V.looks_sci_notation("9.99999E+011")
    assert not V.looks_sci_notation("9999999999")


def test_fir_key_and_police_station_matching():
    assert V.fir_key("Cr.No 0742 / 2025 U/s 8(c)") == "742/2025"
    assert V.fir_key("742-25") == "742/2025"
    assert V.fir_key("no number here") is None
    assert V.ps_similarity("Alwal PS", "Alwal Police Station") == 1.0
    assert V.ps_similarity("Alwal", "Jeedimetla") < 0.6


def test_name_similarity_ignores_order_alias_and_relation_words():
    assert V.name_similarity("Ravi Kumar @ Bittu", "Kumar Ravi") >= 0.9
    assert V.name_similarity("Ravi Kumar", "Suresh Reddy") < 0.5
    assert V.name_similarity("", "Ravi") == 0.0


def test_cross_check_confidence_levels():
    meta = {"cctns_fir_num": "742/2025", "cctns_ps_name": "Alwal", "cctns_person_name": "Ravi Kumar",
            "cctns_relative_name": "Suresh"}
    ok = {"Cr_No": "742/2025", "Police_Station": "Alwal PS", "Name_of_Accused": "Ravi Kumar @ Bittu", "Father_Name": "Suresh"}
    r = V.cross_check_ir(ok, meta)
    assert r["confidence"] == "high" and not r["flags"]
    bad_ps = {**ok, "Police_Station": "Jeedimetla"}
    r = V.cross_check_ir(bad_ps, meta)
    assert r["confidence"] == "medium" and "police_station_differs_from_cctns" in r["flags"]
    assert V.cross_check_ir({}, meta)["confidence"] == "low"  # nothing to compare
    assert V.cross_check_ir(ok, {})["confidence"] == "low"  # no CCTNS values: cannot be confirmed


def test_father_name_mismatch_forces_low_confidence():
    """A wrong-person match with a similar name usually also has a different father/relative name: a confirmed
    father_name mismatch must outweigh everything else matching, not be silently ignored by the confidence formula."""
    meta = {"cctns_fir_num": "742/2025", "cctns_ps_name": "Alwal", "cctns_person_name": "Ravi Kumar",
            "cctns_relative_name": "Suresh"}
    same_name_different_father = {"Cr_No": "742/2025", "Police_Station": "Alwal PS", "Name_of_Accused": "Ravi Kumar",
                                   "Father_Name": "Someone Else Entirely"}
    r = V.cross_check_ir(same_name_different_father, meta)
    assert r["confidence"] == "low"
    assert r["checks"]["father_name"]["status"] == "mismatch"
    assert "father_name_differs_from_cctns" in r["flags"]


def test_high_confidence_requires_father_name_to_also_match():
    """"high" means every comparable field agrees, including father_name -- it is not granted just because
    father_name was never compared (e.g. CCTNS has no relative_name on file)."""
    meta_no_relative = {"cctns_fir_num": "742/2025", "cctns_ps_name": "Alwal", "cctns_person_name": "Ravi Kumar"}
    candidate = {"Cr_No": "742/2025", "Police_Station": "Alwal PS", "Name_of_Accused": "Ravi Kumar",
                 "Father_Name": "Suresh"}
    r = V.cross_check_ir(candidate, meta_no_relative)
    assert r["checks"]["father_name"]["status"] == "not_compared"
    assert r["confidence"] == "medium"  # cr_no + police_station + name all agree, but father_name was never confirmed


def test_chargesheet_values_found_in_text():
    text = "Cr. No.   742 / 2025   Charge sheet No. 329/2025"
    found = V.text_contains_values(text, {"fir_num": "742/2025", "chargesheet_no": "329/2025", "court_case_num": "SC 55/2026"})
    assert found == {"fir_num": True, "chargesheet_no": True, "court_case_num": False}
    assert V.text_contains_values(text, {"fir_num": None}) == {}
