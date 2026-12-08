"""NE CIR reporter: caption parties beat filename abbreviations (infra-75)."""

from pathlib import Path
from urllib.parse import quote

import pytest

from perb_data_collection.collectors.ne_cir_reporter import (
    enrich_row_from_decision_html,
    parse_decision_caption,
    parse_decision_filename,
    _scrub_employer_as_union,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def test_caption_parses_petitioner_union_and_respondent_employer():
    html = (FIXTURES / "ne_cir_decision_lincoln_firefighters.html").read_text()
    employer, union = parse_decision_caption(html)
    assert "CITY OF LINCOLN" in employer.upper()
    assert "FIREFIGHTERS" in union.upper()


def test_caption_parses_nape_vs_state():
    html = (FIXTURES / "ne_cir_decision_nape_corrections.html").read_text()
    employer, union = parse_decision_caption(html)
    assert "STATE OF NEBRASKA" in employer.upper()
    assert "NEBRASKA ASSOCIATION OF PUBLIC EMPLOYEES" in union.upper()


def test_enrich_overrides_filename_abbreviation():
    row = parse_decision_filename(
        "data/reporter/19/19_CIR_1__(2013)_Lincoln_Firefighters_Ass'n_City_of_Lincoln.htm",
        volume_dir="19_CIR_xx",
        volume_page_url="https://example/vol",
        scraped_at="2026-08-31T00:00:00+00:00",
    )
    assert row is not None
    html = (FIXTURES / "ne_cir_decision_lincoln_firefighters.html").read_text()
    enriched = enrich_row_from_decision_html(row, html)
    assert "CITY OF LINCOLN" in enriched["employer_name"].upper()
    assert "FIREFIGHTERS" in enriched["union_name"].upper()


def test_state_of_ne_is_not_left_in_union_column():
    employer, union = _scrub_employer_as_union("Something", "STATE OF NE")
    assert union == ""
    assert employer == "Something"
    employer2, union2 = _scrub_employer_as_union("", "STATE OF NE")
    assert union2 == ""
    assert "STATE OF NE" in employer2.upper()


# --- 19 CIR 191 (2017): a real Word "Save as Web Page" export -------------

def test_word_export_metadata_and_entities_stay_out_of_the_parties():
    html = (FIXTURES / "ne_cir_19_cir_191_2017_ibew_1536_v_les.htm").read_text()
    employer, union = parse_decision_caption(html)
    assert union == "INTERNATIONAL BROTHERHOOD OF ELECTRICAL WORKERS, IBEW LOCAL 1536"
    assert employer == (
        "LINCOLN ELECTRIC SYSTEM, a division of the City of Lincoln, a municipal "
        "corporation and political subdivision of the state of Nebraska"
    )
    for junk in ("15.00", "EN-US", "X-NONE", "&nbsp", "nbsp", ")", "Respondent", "Case No"):
        assert junk not in employer and junk not in union


def test_word_export_case_number_and_filed_date():
    from perb_data_collection.collectors.ne_cir_reporter import parse_decision_document

    html = (FIXTURES / "ne_cir_19_cir_191_2017_ibew_1536_v_les.htm").read_text()
    parsed = parse_decision_document(html)
    # Source-wrapped across two lines ("Case" / "No. 1427"); it used to read 142.
    assert parsed["cir_case_number"] == "1427"
    assert (parsed["decision_date"], parsed["decision_date_precision"]) == ("2017-03-06", "day")


def test_enrich_marks_the_caption_as_the_party_source():
    row = parse_decision_filename(
        "data/reporter/19_CIR_xx/19_CIR_191_(2017)_IBEW_1536_v_LES.htm",
        volume_dir="19_CIR_xx",
        volume_page_url="https://example/vol",
        scraped_at="2026-09-29T00:00:00+00:00",
    )
    html = (FIXTURES / "ne_cir_19_cir_191_2017_ibew_1536_v_les.htm").read_text()
    enriched = enrich_row_from_decision_html(row, html)
    assert enriched["party_source"] == "caption"
    assert enriched["decision_date"] == "2017-03-06"
    assert enriched["decision_year"] == "2017"
    assert "IBEW LOCAL 1536" in enriched["union_name"]


def _volume_one_row(citation: str) -> dict[str, str]:
    filename = quote(citation.replace(" ", "_"))
    row = parse_decision_filename(
        f"data/reporter/1_CIR_xx/{filename}.html",
        volume_dir="1_CIR_xx",
        volume_page_url="https://example/vol",
        scraped_at="2026-12-01T00:00:00+00:00",
    )
    assert row is not None
    return row


@pytest.mark.parametrize(
    ("citation", "page", "year"),
    [
        ("1 CIR 1 (1948)", "1", "1948"),
        ("1 CIR 22 (1968). Case #22 appealed on May 23, 1968. Appeal", "22", "1968"),
        ("1 CIR 33 (1971). Affirmed. 189 Neb. 37, 199 N.W.2d 747 (1972)", "33", "1971"),
        ("1 CIR 34 (1971). Affirmed. 188 Neb. 772, 199 N.W. 2d 752 (1972)", "34", "1971"),
        ("1 CIR 35,36,38 (1971)", "35", "1971"),
        ("1 CIR 24-1 (1970), 1 CIR 24-10 (1972), 1 CIR 24-13 (1972)", "24", "1970"),
        ("1 CIR 17 (from 1963 to 1967). Reversed. 179 Neb. 455 (1970)", "17", "1967"),
        ("1 CIR 17. Reversed. 179 Neb. 455, 138 N.W.2d 422 (1970)", "17", ""),
    ],
)
def test_filename_uses_cir_page_and_year_without_guessing_parties(citation, page, year):
    row = _volume_one_row(citation)
    assert (row["cir_page"], row["decision_year"], row["decision_date_precision"]) == (
        page, year, "year" if year else ""
    )
    assert row["decision_date"] == ""
    assert row["employer_name"] == row["union_name"] == row["party_source"] == ""


def test_legacy_caption_keeps_first_labeled_parties_and_cleans_table_cells():
    row = _volume_one_row("1 CIR 35,36,38 (1971)")
    html = (FIXTURES / "ne_cir_decision_central_city.html").read_text()
    enriched = enrich_row_from_decision_html(row, html)
    assert enriched["union_name"] == "CENTRAL CITY EDUCATION ASSOCIATION"
    assert enriched["employer_name"] == (
        "THE SCHOOL DISTRICT OF CENTRAL CITY, IN THE COUNTY OF MERRICK, IN THE STATE OF "
        "NEBRASKA, A Political Subdivision also known as CENTRAL CITY PUBLIC SCHOOLS"
    )
    assert enriched["party_source"] == "caption"


def test_legacy_caption_assigns_roles_by_content_and_filed_date_wins():
    row = _volume_one_row("1 CIR 24-1 (1970), 1 CIR 24-10 (1972)")
    html = (FIXTURES / "ne_cir_decision_employer_plaintiff.html").read_text()
    enriched = enrich_row_from_decision_html(row, html)
    assert enriched["employer_name"] == "CITY OF LINCOLN"
    assert enriched["union_name"] == "MUNICIPAL EMPLOYEES COUNCIL"
    assert (enriched["decision_date"], enriched["decision_year"]) == ("1971-02-03", "1971")
    assert enriched["decision_date_precision"] == "day"


def test_court_heading_is_not_an_employer():
    row = _volume_one_row("1 CIR 22 (1968) IN THE COURT OF INDUSTRIAL RELATIONS")
    html = (FIXTURES / "ne_cir_decision_missing_employer.html").read_text()
    enriched = enrich_row_from_decision_html(row, html)
    assert row["employer_name"] == enriched["employer_name"] == ""
    assert enriched["union_name"] == "LOCAL 12"


def _named_row(stem: str) -> dict[str, str]:
    row = parse_decision_filename(
        f"data/reporter/14_CIR/{quote(stem)}.html",
        volume_dir="14_CIR",
        volume_page_url="https://example/vol",
        scraped_at="2026-12-01T00:00:00+00:00",
    )
    assert row is not None
    return row


@pytest.mark.parametrize(
    ("stem", "employer", "union"),
    [
        # The employer filed: the side after "v" is the union.
        ("14_CIR_167_(2003)_City_of_Plattsmouth_v_Int_Union_Op_Eng_571",
         "City of Plattsmouth", "Int Union Op Eng 571"),
        # The usual order, and an employer the role tokens do not recognise.
        ("13_CIR_342_(2000)_McCook_ESP_Assn_v_McCook_Pub_Schools",
         "McCook Pub Schools", "McCook ESP Assn"),
        ("16_CIR_394_(2009)_IBEW_763_v_OPPD", "OPPD", "IBEW 763"),
        # An individual against a union is not an employer.
        ("15_CIR_1_(2004)_Regina_Davis_et_al_v_FOP_Lodge_8_Douglas_Co",
         "", "FOP Lodge 8 Douglas Co"),
    ],
)
def test_filename_parties_follow_content_not_position(stem, employer, union):
    row = _named_row(stem)
    assert (row["employer_name"], row["union_name"]) == (employer, union)
    assert row["decision_year"] and row["decision_date_precision"] == "year"
