from ocr_batch.cs_keys import extract_keys


def test_labelled_fields_are_used_first():
    fields = [{"label": "District", "value": "Warangal"}, {"label": "Police Station", "value": "Neckonda"},
              {"label": "Cr. No.", "value": "295/2025"}, {"label": "Year", "value": "2025"},
              {"label": "Charge sheet No.", "value": "329/2025"}, {"label": "Date", "value": "25-01-2026"},
              {"label": "Act/Sections", "value": "8 c,r/w20(b)(ii)(B) NDPSA."}]
    out = extract_keys(fields, "")
    assert out["keys"]["cr_no"] == "295/2025" and out["keys"]["police_station"] == "Neckonda"
    assert out["keys"]["chargesheet_date"] == "25-01-2026"
    assert set(out["sources"].values()) == {"field"}


def test_one_line_cover_page_is_read_from_the_text():
    text = "CHARGE SHEET U/s.173 Cr.P.C. 1.Dist:Medak, P.S: Manoharabad, Year:2021, FIR No.172/21, Dtd: 26-10-2021. Act & Sections 3). Charge Sheet Date: 18-12-2021"
    out = extract_keys([], text)
    k = out["keys"]
    assert (k["district"], k["police_station"], k["year"]) == ("Medak", "Manoharabad", "2021")
    assert k["cr_no"] == "172/2021" and k["fir_date"] == "26-10-2021" and k["chargesheet_date"] == "18-12-2021"
    assert out["sources"]["cr_no"] == "text"


def test_cover_page_variants_seen_in_real_scans():
    # "PS." with a dot, "FIR.No." with a dot, "Date:" instead of "Dtd:"
    a = extract_keys([], "1. Dist: Rajanna-Sircilla. PS. Gambhiraopet. Year: 2020 FIR.No. 74/2020 Date: 18-05-2020")["keys"]
    assert (a["district"], a["police_station"], a["cr_no"], a["fir_date"]) == ("Rajanna-Sircilla", "Gambhiraopet", "74/2020", "18-05-2020")
    # the FIR number printed without a year takes the printed Year
    b = extract_keys([], "Dist: Medak, P.S: Toopran, Year: 2019, FIR No. 121, Dated: 20.09.2019")["keys"]
    assert (b["district"], b["police_station"], b["cr_no"], b["fir_date"]) == ("Medak", "Toopran", "121/2019", "20.09.2019")


def test_nothing_is_invented_when_the_page_does_not_print_a_key():
    out = extract_keys([], "CHARGE SHEET no identifying numbers here")
    assert out == {"keys": {}, "sources": {}}


def test_bare_number_is_completed_with_the_printed_year():
    out = extract_keys([{"label": "Cr No", "value": "88"}, {"label": "Year", "value": "2024"}], "")
    assert out["keys"]["cr_no"] == "88/2024"


def test_a_broken_template_placeholder_printed_on_the_source_form_is_not_stored_as_a_date():
    """Some source forms genuinely print a broken template placeholder ("-= Error =-") right where the charge
    sheet date belongs -- it is on the page, not an OCR mistake, so the labelled field really does say that. It
    must not be accepted as a date value."""
    fields = [{"label": "Date", "value": "-= Error =-"}, {"label": "Cr. No.", "value": "109/2026"}]
    out = extract_keys(fields, "Dated 27-04-2026")
    assert "chargesheet_date" not in out["keys"]
    assert out["keys"]["cr_no"] == "109/2026"


def test_a_broken_placeholder_still_allows_the_text_scan_fallback_to_find_a_real_date():
    fields = [{"label": "Date", "value": "-= Error =-"}]
    out = extract_keys(fields, "Charge Sheet Date: 18-12-2021")
    assert out["keys"]["chargesheet_date"] == "18-12-2021"
    assert out["sources"]["chargesheet_date"] == "text"


def test_a_police_station_cell_that_absorbed_the_next_form_rows_is_rejected():
    """OCR layouts sometimes glue Year / FIR into the P.S. value cell. That must not be stored as the station name."""
    fields = [{"label": "Police Station", "value": "GOPALAPURAM DIVN : GOPALAPURAM YEAR : 2024"}]
    out = extract_keys(fields, "P.S: Gopalapuram, Year: 2024, FIR No. 10/2024")
    assert out["keys"]["police_station"] == "Gopalapuram"
    assert out["sources"]["police_station"] == "text"


def test_a_prose_sentence_in_the_police_station_cell_is_rejected():
    fields = [{"label": "Police Station", "value": "Jagtial town. He is the Police personnel"}]
    out = extract_keys(fields, "")
    assert "police_station" not in out["keys"]
    # same bleed without a period still fails the word-count guard
    fields = [{"label": "Police Station", "value": "Jagtial town He is the Police personnel"}]
    assert "police_station" not in extract_keys(fields, "")["keys"]


def test_a_date_cell_that_absorbed_act_sections_keeps_only_the_leading_date():
    fields = [{
        "label": "Date",
        "value": ("29.06.2024 4. Act: Drugs Psychotropic Substances Act- 1985 Narcotic and : "
                  "8 (C) r/w20 (b) (ii) (A) of NDPS Act - 1985 5. Type of Final Form/ Report : Charge Sheet"),
    }]
    out = extract_keys(fields, "")
    assert out["keys"]["chargesheet_date"] == "29.06.2024"


def test_fir_date_bleed_into_final_report_text_keeps_only_the_leading_date():
    fields = [{
        "label": "FIR Date",
        "value": "02-11-2023 Final Report/Charge Sheet No & date -1.2024 I Dated. Act/Sections U/s 8(c)",
    }]
    out = extract_keys(fields, "")
    assert out["keys"]["fir_date"] == "02-11-2023"


def test_a_chargesheet_number_that_is_only_a_year_slash_is_rejected():
    fields = [{"label": "Charge sheet No.", "value": "/2022"}]
    out = extract_keys(fields, "Charge Sheet No. 70/2024")
    assert out["keys"]["chargesheet_no"] == "70/2024"
    assert out["sources"]["chargesheet_no"] == "text"
