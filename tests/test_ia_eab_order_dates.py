"""Iowa EAB: the order's own date, read from each certification PDF (CLRR infra-113).

Fixtures are OCR text of real orders: 1083 (2009, signed), 297 (2017, signed a
month before its SuPERB filing stamp), 448 (1995, handwritten day), 292 (1980,
"NOW, on this 20th day of August , 1980").
"""

from __future__ import annotations

from pathlib import Path

import pytest

from perb_data_collection.collectors import ia_eab_unit_certifications as ia
from perb_data_collection.pdf_probe import PdfProbe

FIXTURES = Path(__file__).parent / "fixtures"


def _ocr_text(media_id: str) -> str:
    return FIXTURES.joinpath(f"ia_eab_order_{media_id}_ocr.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("media_id", "iso", "precision", "title", "case"),
    [
        ("1083", "2009-07-28", "day", "ORDER OF CERTIFICATION", "8131"),
        ("297", "2017-08-26", "day", "ORDER OF CERTIFICATION", "101993"),
        ("448", "1995-09-01", "month", "ORDER OF CERTIFICATION", "5158"),
        ("292", "1980-08-20", "day", "ORDER OF CERTIFICATION", "1471"),
    ],
)
def test_signed_date_title_and_case_from_real_orders(media_id, iso, precision, title, case):
    parsed = ia.parse_order_text(_ocr_text(media_id))
    assert (parsed["order_date"], parsed["order_date_precision"]) == (iso, precision)
    assert parsed["order_date_source"] == "dated_at"
    assert (parsed["order_title"], parsed["case_number"]) == (title, case)


def test_filing_stamp_is_only_the_fallback():
    # 297's signature (August 26) wins over its stamp (September 26).
    assert ia.parse_order_text(_ocr_text("297"))["order_date"] == "2017-08-26"
    stamp_only = ia.parse_order_text("Electronically Filed\n2017-11-07 07:21:03\nPERB\nBU-0675")
    assert stamp_only["order_date"] == "2017-11-07"
    assert stamp_only["order_date_source"] == "electronically_filed"


def test_no_date_is_left_blank():
    parsed = ia.parse_order_text("STATE OF IOWA\nORDER OF CERTIFICATION\nCASE NO. 1234")
    assert parsed["order_date"] == parsed["order_date_source"] == ""
    assert parsed["case_number"] == "1234"


def _patch_probe(monkeypatch, *, image_only: bool, pages: int = 1) -> None:
    probe = PdfProbe(is_image_only=image_only, page_count_hint=pages)
    monkeypatch.setattr(ia, "probe_pdf_bytes", lambda _data: probe)


def test_stamp_over_a_scan_is_ocred_for_the_signed_date(monkeypatch):
    _patch_probe(monkeypatch, image_only=False)
    calls = []

    def ocr(_data, *, first_page, last_page):
        calls.append((first_page, last_page))
        return _ocr_text("1083")

    columns = ia.document_columns(
        b"%PDF", pdf_to_text=lambda _d: "Electronically Filed 2017-11-07", ocr=ocr
    )
    assert calls == [(1, 1)]
    assert (columns["order_date"], columns["order_date_source"]) == ("2009-07-28", "dated_at")
    assert (columns["document_text_method"], columns["pdf_fetch_status"]) == ("ocr", "ok")


def test_long_amendment_reads_its_last_pages_when_the_head_has_no_date(monkeypatch):
    _patch_probe(monkeypatch, image_only=True, pages=6)
    calls = []

    def ocr(_data, *, first_page, last_page):
        calls.append((first_page, last_page))
        return "INCLUDED: all teachers" if first_page == 1 else _ocr_text("1083")

    columns = ia.document_columns(b"%PDF", ocr=ocr)
    assert calls == [(1, 2), (5, 6)]
    assert columns["order_date"] == "2009-07-28"


def test_scan_without_ocr_says_so(monkeypatch):
    _patch_probe(monkeypatch, image_only=True)
    columns = ia.document_columns(b"%PDF", ocr=lambda *_a, **_k: None)
    assert columns["pdf_fetch_status"] == "image_only_ocr_unavailable"
    assert columns["order_date"] == ""


def test_a_failed_fetch_does_not_end_the_run(monkeypatch):
    _patch_probe(monkeypatch, image_only=True)
    rows = [
        {"media_id": "1", "pdf_url": "https://eab.iowa.gov/media/1/download"},
        {"media_id": "2", "pdf_url": "https://eab.iowa.gov/media/2/download"},
    ]

    def fetch(url, *, delay_seconds):
        if "/1/" in url:
            raise RuntimeError("HTTP 503")
        return b"%PDF"

    stats = ia.read_documents(rows, fetch_pdf=fetch, ocr=lambda *_a, **_k: _ocr_text("292"))
    assert rows[0]["pdf_fetch_status"] == "fetch_failed"
    assert rows[1]["order_date"] == "1980-08-20"
    assert stats == {"rows": 2, "dated": 1, "ocr": 1, "failures": 1}


def test_document_columns_trail_the_listing_columns():
    assert ia.WIDE_FIELDNAMES[: ia.WIDE_FIELDNAMES.index("scraped_at") + 1][-1] == "scraped_at"
    assert ia.WIDE_FIELDNAMES[-len(ia.DOCUMENT_COLUMNS) :] == ia.DOCUMENT_COLUMNS
    row = ia.parse_listing_title(
        media_id="930",
        title="Central Rivers AEA and CWA Local 7170",
        pdf_url="https://eab.iowa.gov/media/930/download?inline",
        listing_url="https://eab.iowa.gov/area-education-agencies-aeas",
        employer_type="area_education_agencies",
        scraped_at="2026-12-07T00:00:00+00:00",
    )
    assert list(row) == list(ia.WIDE_FIELDNAMES)
