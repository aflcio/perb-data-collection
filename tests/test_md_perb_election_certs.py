"""Tests for Maryland PERB election certification scrape parsing."""

from __future__ import annotations

from pathlib import Path

import pytest

from perb_data_collection.collectors.md_perb_election_certs import (
    _parse_listing_items,
    scrape_election_certifications,
)


def test_parse_listing_items_from_fixture() -> None:
    html = (Path(__file__).parent / "fixtures" / "md_perb_election_certs_page.html").read_text()
    rows = _parse_listing_items(html, scraped_at="2026-07-09T00:00:00+00:00")
    assert len(rows) >= 30
    sample = rows[0]
    assert sample["canonical_case_type"] == "CERTIFICATION"
    assert sample["source_agency_code"] == "MD_PERB"
    assert sample["pdf_url"].startswith("https://laborboard.maryland.gov/")
    rows_by_key = {row["row_key"]: row for row in rows}
    assert rows_by_key["MD_PERB:418"]["employer_name"] == "Howard Community College"
    assert rows_by_key["MD_PERB:418"]["union_name"] == (
        "Service Employees International Union, Local 500"
    )
    assert rows_by_key["MD_PERB:379"]["case_number"] == "SHELRB EL 07-01"
    assert rows_by_key["MD_PERB:346"]["canonical_case_type"] == "ULP"
    assert rows_by_key["MD_PERB:418"]["document_description"] == (
        "Certification Of Representative"
    )
    assert "MD_PERB:500" not in rows_by_key
    assert rows_by_key["MD_PERB:502"]["case_number"] == "PERB EL 2026-01"
    assert rows_by_key["MD_PERB:502"]["employer_name"] == "State of Maryland"
    assert rows_by_key["MD_PERB:502"]["union_name"] == (
        "Maryland Professional Employees Council"
    )


def test_parse_listing_items_accepts_single_class_markup() -> None:
    """The pre-2026-09-30 markup carried one class on each article."""
    html = (Path(__file__).parent / "fixtures" / "md_perb_election_certs_page.html").read_text()
    multi = 'class="maryland-listing-item__container maryland-listing-item__"'
    assert html.count(multi) == 37
    single = html.replace(multi, 'class="maryland-listing-item__container"')
    assert len(_parse_listing_items(single, scraped_at="x")) == 37
    assert len(_parse_listing_items(html, scraped_at="x")) == 37


def test_parse_listing_items_accepts_class_as_first_attribute() -> None:
    """Before 2026-12-01 no data-component-id attribute came ahead of class."""
    html = (Path(__file__).parent / "fixtures" / "md_perb_election_certs_page.html").read_text()
    component = '<article data-component-id="maryland:listing_page_item" class='
    assert html.count(component) == 37
    rows = _parse_listing_items(html, scraped_at="x")
    assert len(rows) == 37
    assert all("/media/" in row["pdf_url"] for row in rows)
    assert _parse_listing_items(html.replace(component, "<article class="), scraped_at="x") == rows


def test_scrape_election_certifications_uses_fixture() -> None:
    html = (Path(__file__).parent / "fixtures" / "md_perb_election_certs_page.html").read_text()

    def fake_fetch(url: str, **kwargs: object) -> str:
        return html

    rows = scrape_election_certifications(fetch_html=fake_fetch)
    assert len(rows) == 35
    row_keys = {row["row_key"] for row in rows}
    assert "MD_PERB:412" not in row_keys
    assert "MD_PERB:425" not in row_keys
    assert all(row["employer_name"] for row in rows)
    assert all(row["union_name"] for row in rows)


def test_scrape_raises_when_displayed_total_mismatches() -> None:
    html = (Path(__file__).parent / "fixtures" / "md_perb_election_certs_page.html").read_text()
    html = html.replace("Displaying 1 - 37 of 37 results.", "Displaying 1 - 37 of 99 results.")

    def fake_fetch(url: str, **kwargs: object) -> str:
        return html

    with pytest.raises(RuntimeError, match="99 results"):
        scrape_election_certifications(fetch_html=fake_fetch)
