"""Mapping of the standard IR template onto IR-54 columns (synthetic template JSON)."""

from ocr_batch import irmap, validate as V


def _aad():
    for d in "0123456789":
        if V.aadhaar_valid("23456789012" + d):
            return "23456789012" + d


def _std(**sections):
    return {"sections": sections}


def _base():
    return _std(
        s00_narrative={"report_date": "17.09.2025", "officer": "Sub Inspector", "officer_station": "Alwal PS",
                       "part1_facts": "Facts of the case ...", "part3_facts": None},
        s01_individual_particulars={"name_first": "Ravi Kumar", "name_middle": None, "name_last": "Kumar", "alias": "Bittu",
                                    "father_name": "Suresh", "age": "30", "nationality": "Indain",
                                    "present_address": "H.No 1, Alwal", "permanent_address": "--do--"},
        s02_unique_identifiers={"mobile_number": "9876543210, 12345", "aadhaar_number": _aad(), "pan_card": "bad",
                                "social_media_account": "insta_ravi, fb_ravi"},
        s16_arrest_particulars={"crime_no_section": "Cr.No 742/2025 U/s 8(c) r/w 20(b)(ii)(A) NDPS Act",
                                "police_station": "Arresting PS", "district_unit": "Cyberabad"},
        s17_previous_cases={"cases": [{"cr_no": "10/2020", "ps": "Alwal", "section_of_law": "20(b)", "dist_unit_division": "Cyb"},
                                      {"cr_no": None, "ps": None}]},
        s24_present_whereabouts={"status": {"selected": "In jail", "other": None}},
    )


def test_main_columns_children_and_validation():
    m = irmap.to_ir54(_base(), {})
    main = m["main"]
    assert main["Name_of_Accused"] == "Ravi Kumar @ Bittu"  # the repeated 'Kumar' is not added twice; the alias follows '@'
    assert main["IR_of_Accused"] == "Ravi Kumar"
    assert main["Nationality"] == "Indian"
    assert main["Mobile_No"] == "9876543210"  # '12345' is not a mobile number
    assert main["Aadhar_No"] == _aad()
    assert "PAN_No" not in main and m["rejected"]["PAN_No"] == "bad"  # failed validation: kept for review, not written
    assert main["Cr_No"] == "742/2025"
    assert main["Section_of_Law"].startswith("8(c) r/w 20(b)(ii)(A) NDPS")
    assert main["Accused_Status_Arrested_Absconding"] == "Arrested"
    assert main["Date_of_Report"] == "2025-09-17"
    assert main["Investigation_officer"] == "Sub Inspector, Alwal PS"
    assert "Native_Address" not in main and "ditto" in m["rejected"]["Native_Address"]
    assert [c["Previous_Cr_No"] for c in m["children"]["previous_cases"]] == ["10/2020"]  # blank row dropped
    assert [c["Social_Media_Accounts"] for c in m["children"]["social_media"]] == ["insta_ravi", "fb_ravi"]
    assert "Mode_of_Drug_Delivery" not in main  # deliberately not mapped


def test_cctns_wins_for_key_columns_but_ocr_values_are_kept():
    meta = {"cctns_fir_num": "742/2025", "cctns_ps_name": "Alwal", "cctns_district": "Medchal"}
    m = irmap.to_ir54(_base(), meta)
    assert (m["main"]["Police_Station"], m["provenance"]["Police_Station"]) == ("Alwal", "cctns:cctns_ps_name")
    assert m["main"]["District_Commissionerate"] == "Medchal"
    assert m["ocr_values"]["Police_Station"] == "Arresting PS"  # what the report says is still available
    assert "Police_Station" in m["ocr_values"] and all(not p.startswith("cctns:") for c, p in m["provenance"].items()
                                                         if c in m["ocr_values"] and c not in ("Cr_No", "Police_Station", "District_Commissionerate"))


def test_empty_template_maps_to_nothing_and_never_invents():
    m = irmap.to_ir54(_std(), {})
    assert m["main"] == {} and m["children"] == {} and m["extra"] == {}
    only_db = irmap.to_ir54(_std(), {"cctns_fir_num": "1/2024"})
    assert only_db["ocr_values"] == {} and only_db["main"] == {"Cr_No": "1/2024"}


def test_name_helpers():
    assert irmap.join_name("Ravi Ravi Kumar", None, "Kumar") == "Ravi Kumar"
    assert irmap.clean_name("Ravi Kumar R/o H.No 6-3 Alwal") == ("Ravi Kumar", "ro")
    assert irmap.clean_name("Ravi") == ("Ravi", None)  # never cut to nothing
    assert irmap.normalize_nationality("India") == "Indian"
    assert irmap.normalize_nationality("Nigerian") == "Nigerian"


def test_sections_text_split():
    assert irmap.split_sections_text("166/2025") is None
    assert irmap.split_sections_text("8(c) r/w 20(b)(ii)(A) & 27(b) NDPS Act-1985") == "8(c) r/w 20(b)(ii)(A) & 27(b) NDPS Act-1985"
    assert irmap.split_sections_text("Cr.No 5/2024 U/s 20(b) NDPS Act").endswith("NDPS Act")
