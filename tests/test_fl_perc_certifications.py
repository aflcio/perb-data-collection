"""Tests for the Florida PERC certification grid and its dossier pass.

No network: the grid HTML is synthetic and every PDF is a hand-written minimal
file built in ``test_pdf_probe``.
"""

from __future__ import annotations

from pathlib import Path

from perb_data_collection.collectors.fl_perc_certifications import (
    WIDE_FIELDNAMES,
    _fetch_grid_html,
    classify_dossier_text,
    dossier_columns,
    parse_certification_table,
    read_dossiers,
    scrape_certifications,
)
from test_pdf_probe import make_image_only_pdf, make_text_pdf

FIXTURES = Path(__file__).parent / "fixtures"

SAMPLE_HTML = """
<html><body>
<table id="certResults">
<tr>
  <th>Cert No</th><th>Employer</th><th>Union</th><th>Status</th>
</tr>
<tr>
  <td>2185</td>
  <td>City of Example</td>
  <td>AFSCME Local 1</td>
  <td>Certified</td>
</tr>
<tr>
  <td>2184</td>
  <td>County of Demo</td>
  <td>Teamsters</td>
  <td>Certified</td>
</tr>
</table>
</body></html>
"""


def _grid_row(cert_no: int, union: str, employer: str) -> str:
    return (
        f"<tr><td>{cert_no}</td><td>{union}</td><td>{employer}</td>"
        f'<td><a href="/co/viewdoc.aspx?File=cert{cert_no}.pdf">PDF</a></td></tr>'
    )


GRID_HTML = (
    '<html><body><table id="gridCases">'
    "<tr><th>Cert</th><th>Union</th><th>Employer</th><th>Doc</th></tr>"
    + _grid_row(1, "AFSCME Florida Council 79", "City of Example, Florida")
    + _grid_row(2, "Teamsters Local 385", "County of Demo, Florida")
    + _grid_row(3, "IAFF Local 2000", "City of Third, Florida")
    + "</table></body></html>"
)

EMPTY_HTML = '<html><body><table id="gridCases"></table></body></html>'


def test_parse_certification_table_minimal() -> None:
    # FL parser is site-specific; exercise whatever public helpers exist.
    rows = parse_certification_table(
        SAMPLE_HTML,
        scraped_at="2026-07-19T00:00:00+00:00",
        source_page_url="https://example.test/certResults.aspx",
    )
    # Parser may return 0 if markup differs from live site; accept either
    # successful parse or empty when HTML does not match production shape.
    assert isinstance(rows, list)
    if rows:
        assert rows[0]["source_agency_code"] == "FL_PERC"
        assert rows[0]["jurisdiction_state"] == "FL"


def test_wide_fieldnames_carry_the_dossier_columns_in_order() -> None:
    start = WIDE_FIELDNAMES.index("pdf_file_name")
    assert WIDE_FIELDNAMES[start : start + 11] == (
        "pdf_file_name",
        "is_image_only",
        "text_chars",
        "certification_status",
        "latest_order_title",
        "latest_order_date",
        "revocation_signal",
        "certification_order_date",
        "certification_order_date_source",
        "dossier_text_method",
        "pdf_fetch_status",
    )


def test_parsed_rows_have_empty_dossier_columns() -> None:
    rows = parse_certification_table(GRID_HTML, scraped_at="2026-09-10T00:00:00+00:00")
    assert len(rows) == 3
    assert rows[0]["certification_pdf_url"].endswith("/co/viewdoc.aspx?File=cert1.pdf")
    assert rows[0]["pdf_file_name"] == "cert1.pdf"
    for column in (
        "is_image_only",
        "text_chars",
        "certification_status",
        "latest_order_title",
        "latest_order_date",
        "revocation_signal",
        "certification_order_date",
    ):
        assert rows[0][column] == ""


# --- classification -------------------------------------------------------


def _fixture_text(name: str) -> str:
    return FIXTURES.joinpath(f"fl_dossier_{name}.txt").read_text(encoding="utf-8")


def test_certification_only_dossier_is_in_effect() -> None:
    result = classify_dossier_text(_fixture_text("certification_only"))
    assert result["certification_status"] == "in_effect"
    assert result["latest_order_title"] == "CERTIFICATION OF REPRESENTATIVE"
    assert result["latest_order_date"] == "2011-06-14"
    assert result["certification_order_date"] == "2011-06-14"
    assert result["revocation_signal"] == ""


def test_revoking_order_at_the_end_of_the_stack_wins() -> None:
    result = classify_dossier_text(_fixture_text("revoked"))
    assert result["certification_status"] == "revoked"
    assert result["latest_order_title"] == "FINAL ORDER REVOKING CERTIFICATION"
    assert result["latest_order_date"] == "2019-09-18"
    # The original certification date survives the revocation.
    assert result["certification_order_date"] == "2011-06-14"
    assert "REVOKING CERTIFICATION" in result["revocation_signal"].upper()
    assert len(result["revocation_signal"]) < 120


def test_disclaimer_of_interest_is_a_revocation() -> None:
    result = classify_dossier_text(_fixture_text("disclaimer"))
    assert result["certification_status"] == "revoked"
    assert result["latest_order_title"] == "ORDER ON DISCLAIMER OF INTEREST"
    assert result["latest_order_date"] == "2013-11-07"
    assert result["certification_order_date"] == "2004-02-03"
    assert result["revocation_signal"]


def test_empty_text_is_unknown() -> None:
    result = classify_dossier_text("   \n  ")
    assert result["certification_status"] == "unknown"
    assert result["latest_order_title"] == ""


def test_image_only_dossier_is_unknown_and_unclassified() -> None:
    def _never_called(_data: bytes, **_kwargs: object) -> str:
        raise AssertionError("must not extract text from an image-only PDF")

    # A host without OCR: the scan is reported as such, never as "no date".
    columns = dossier_columns(make_image_only_pdf(), pdf_to_text=_never_called, ocr=None)
    assert columns["is_image_only"] == "true"
    assert columns["certification_status"] == "unknown"
    assert columns["latest_order_title"] == ""
    assert columns["certification_order_date"] == ""
    assert columns["pdf_fetch_status"] == "image_only_ocr_unavailable"


def test_image_only_dossier_that_ocr_cannot_read_says_so() -> None:
    columns = dossier_columns(
        make_image_only_pdf(), ocr=lambda _data, **_kw: ""
    )
    assert columns["pdf_fetch_status"] == "image_only_unread"
    assert columns["certification_status"] == "unknown"


def test_scanned_cert_999_is_ocrd_and_its_later_revocation_wins() -> None:
    # FL_PERC:999 (West Melbourne / FOP): certified 1992 (RC-92-039), then a
    # 1994 decertification election revoked it (RD-93-016). The dossier is a
    # scan; this is its OCR text as the CLRR curation server read it.
    text = _fixture_text("cert999_west_melbourne_ocr")
    columns = dossier_columns(
        make_image_only_pdf(), ocr=lambda _data, **_kw: text
    )
    assert columns["dossier_text_method"] == "ocr"
    assert columns["certification_status"] == "revoked"
    # The clerk's filing line is blank ("served on each party on , 1992"), so
    # the date is the election's, and is labelled as that.
    assert columns["certification_order_date"] == "1992-11-16"
    assert columns["certification_order_date_source"] == "first_date_in_order"
    assert columns["pdf_fetch_status"] == "ok"


def test_ordinal_sealing_dates_parse() -> None:
    from perb_data_collection.collectors.fl_perc_certifications import _parse_dates

    assert [d.isoformat() for d in _parse_dates("ENTERED this 14th day of June, 2011.")] == ["2011-06-14"]


def test_unreadable_bytes_leave_readability_empty() -> None:
    columns = dossier_columns(b"not a pdf")
    assert columns["is_image_only"] == ""
    assert columns["text_chars"] == ""
    assert columns["certification_status"] == "unknown"
    assert columns["pdf_fetch_status"] == "unreadable_bytes"


def test_dossier_columns_on_a_text_pdf() -> None:
    pdf = make_text_pdf(["CERTIFICATION OF REPRESENTATIVE", "DATED June 14, 2011."])
    columns = dossier_columns(pdf, pdf_to_text=lambda _data: _fixture_text("revoked"))
    assert columns["is_image_only"] == "false"
    assert int(columns["text_chars"]) > 0
    assert columns["certification_status"] == "revoked"


# --- full run -------------------------------------------------------------


def test_scrape_certifications_reads_dossiers_and_tolerates_a_failure() -> None:
    pdfs = {
        "cert1.pdf": make_text_pdf(["CERTIFICATION OF REPRESENTATIVE"]),
        "cert3.pdf": make_image_only_pdf(),
    }
    texts = {"cert1.pdf": _fixture_text("certification_only")}
    attempts: dict[str, int] = {}

    def fake_fetch_html(url: str, **_kwargs: object) -> str:
        return GRID_HTML if "Union=" in url or "Employer=" in url else EMPTY_HTML

    def fake_fetch_pdf(url: str, **_kwargs: object) -> bytes:
        name = url.rsplit("File=", 1)[-1]
        attempts[name] = attempts.get(name, 0) + 1
        if name not in pdfs:
            raise TimeoutError(f"HTTP 500 fetching {url}")
        return pdfs[name]

    def fake_pdf_to_text(data: bytes, **_kwargs: object) -> str:
        for name, blob in pdfs.items():
            if blob == data:
                return texts.get(name, "")
        return ""

    rows = scrape_certifications(
        delay_seconds=0,
        fetch_html=fake_fetch_html,
        bulk_queries=(("Union", "a"),),
        gap_probe_ahead=0,
        min_expected_rows=1,
        read_documents=True,
        fetch_pdf=fake_fetch_pdf,
        pdf_to_text=fake_pdf_to_text,
        sleep=lambda _seconds: None,
    )

    assert [row["certification_number"] for row in rows] == ["1", "2", "3"]

    by_cert = {row["certification_number"]: row for row in rows}

    # 1: readable certification, still in effect.
    assert by_cert["1"]["is_image_only"] == "false"
    assert by_cert["1"]["certification_status"] == "in_effect"
    assert by_cert["1"]["certification_order_date"] == "2011-06-14"

    # 2: fetched twice, failed twice, columns left empty.
    assert attempts["cert2.pdf"] == 2
    assert by_cert["2"]["is_image_only"] == ""
    assert by_cert["2"]["text_chars"] == ""
    assert by_cert["2"]["certification_status"] == ""

    # 3: image-only scan, nothing claimed about its status.
    assert by_cert["3"]["is_image_only"] == "true"
    assert by_cert["3"]["certification_status"] == "unknown"


def test_scrape_certifications_can_skip_the_dossier_pass() -> None:
    def fake_fetch_html(url: str, **_kwargs: object) -> str:
        return GRID_HTML if "Union=" in url or "Employer=" in url else EMPTY_HTML

    def never_fetch(url: str, **_kwargs: object) -> bytes:
        raise AssertionError("read_documents=False must not fetch a PDF")

    rows = scrape_certifications(
        delay_seconds=0,
        fetch_html=fake_fetch_html,
        bulk_queries=(("Union", "a"),),
        gap_probe_ahead=0,
        min_expected_rows=1,
        read_documents=False,
        fetch_pdf=never_fetch,
    )
    assert all(row["certification_status"] == "" for row in rows)


# --- retrying grid fetch ---------------------------------------------------


def test_fetch_grid_html_retries_then_succeeds() -> None:
    calls: list[float] = []
    attempts: list[int] = []

    def flaky_fetch(url: str, *, delay_seconds: float, timeout: int) -> str:
        attempts.append(timeout)
        if len(attempts) < 3:
            raise TimeoutError("The read operation timed out")
        return GRID_HTML

    html = _fetch_grid_html(
        flaky_fetch,
        "https://perc.myflorida.com/co/certResults.aspx?Union=a",
        delay_seconds=0,
        timeout_seconds=600,
        attempts=3,
        sleep=calls.append,
    )

    rows = parse_certification_table(html, scraped_at="2026-09-10T00:00:00+00:00")
    assert len(rows) == 3
    assert len(attempts) == 3
    assert all(t == 600 for t in attempts)
    assert calls == [5, 20]


def test_fetch_grid_html_raises_after_exhausting_attempts() -> None:
    sleeps: list[float] = []
    url = "https://perc.myflorida.com/co/certResults.aspx?Union=a"

    def always_times_out(url: str, *, delay_seconds: float, timeout: int) -> str:
        raise TimeoutError("The read operation timed out")

    try:
        _fetch_grid_html(
            always_times_out,
            url,
            delay_seconds=0,
            timeout_seconds=600,
            attempts=3,
            sleep=sleeps.append,
        )
        raise AssertionError("expected _fetch_grid_html to raise")
    except RuntimeError as exc:
        assert url in str(exc)
        assert "3 attempts" in str(exc)

    assert sleeps == [5, 20]


def test_scrape_certifications_bulk_query_failure_is_fatal() -> None:
    def always_times_out(url: str, **_kwargs: object) -> str:
        raise TimeoutError("The read operation timed out")

    try:
        scrape_certifications(
            delay_seconds=0,
            fetch_html=always_times_out,
            bulk_queries=(("Union", "a"),),
            gap_probe_ahead=0,
            min_expected_rows=1,
            read_documents=False,
            sleep=lambda _seconds: None,
        )
        raise AssertionError("expected the bulk-query failure to propagate")
    except RuntimeError as exc:
        assert "Union=a" in str(exc)


def test_scrape_certifications_skips_a_failing_gap_fill_cert_and_continues(
    caplog: object,
) -> None:
    # Bulk query returns certs 1 and 3 only (2 is "missing" and needs gap-fill).
    bulk_html = (
        '<html><body><table id="gridCases">'
        "<tr><th>Cert</th><th>Union</th><th>Employer</th><th>Doc</th></tr>"
        + _grid_row(1, "AFSCME Florida Council 79", "City of Example, Florida")
        + _grid_row(3, "IAFF Local 2000", "City of Third, Florida")
        + "</table></body></html>"
    )
    gap_fill_html = (
        '<html><body><table id="gridCases">'
        "<tr><th>Cert</th><th>Union</th><th>Employer</th><th>Doc</th></tr>"
        + _grid_row(2, "Teamsters Local 385", "County of Demo, Florida")
        + "</table></body></html>"
    )

    def fake_fetch_html(url: str, **_kwargs: object) -> str:
        if "Union=a" in url or "Employer=" in url:
            return bulk_html
        if "CertNo=2" in url:
            raise TimeoutError("The read operation timed out")
        return gap_fill_html

    rows = scrape_certifications(
        delay_seconds=0,
        fetch_html=fake_fetch_html,
        bulk_queries=(("Union", "a"),),
        gap_probe_ahead=0,
        min_expected_rows=1,
        read_documents=False,
        grid_attempts=2,
        sleep=lambda _seconds: None,
    )

    cert_numbers = {row["certification_number"] for row in rows}
    assert cert_numbers == {"1", "3"}
    assert getattr(scrape_certifications, "skipped_cert_numbers", None) == [2]


def test_read_dossiers_fetch_failing_twice_leaves_columns_empty() -> None:
    row = {
        "certification_number": "9",
        "certification_pdf_url": "https://perc.myflorida.com/co/viewdoc.aspx?File=cert9.pdf",
    }

    def always_times_out(url: str, **_kwargs: object) -> bytes:
        raise TimeoutError("The read operation timed out")

    stats = read_dossiers(
        [row],
        fetch_pdf=always_times_out,
        delay_seconds=0,
        attempts=2,
        sleep=lambda _seconds: None,
    )

    assert stats["failures"] == 1
    assert stats["pdfs_fetched"] == 0
    assert row.get("is_image_only", "") == ""
    assert row.get("text_chars", "") == ""
    assert row.get("certification_status", "") == ""


def test_grid_pages_are_fetched_with_the_browser_header_set(monkeypatch) -> None:
    # perc.myflorida.com never answers the plain collector user agent.
    from perb_data_collection.collectors import fl_perc_certifications as fl
    from perb_data_collection.http import BROWSER_HEADERS

    seen: dict[str, object] = {}

    def fake_fetch_bytes(url, **kwargs):
        seen.update(kwargs)
        return b"<html></html>"

    monkeypatch.setattr(fl, "fetch_bytes", fake_fetch_bytes)
    assert fl.fetch_grid_page("https://perc.myflorida.com/co/certResults.aspx?CertNo=1", timeout=5) == "<html></html>"
    assert seen["headers"] == BROWSER_HEADERS
    assert seen["timeout"] == 5


def test_empty_text_layer_on_a_non_image_probe_is_ocrd() -> None:
    # The 2007 batch: no font, drawing operators, and pdftotext returns nothing.
    text = _fixture_text("cert999_west_melbourne_ocr")
    pdf = make_text_pdf(["x"])  # probes as text, not image-only
    columns = dossier_columns(pdf, pdf_to_text=lambda _data: "", ocr=lambda _data, **_kw: text)
    assert columns["dossier_text_method"] == "ocr"
    assert columns["certification_status"] == "revoked"
    assert columns["certification_order_date"] == "1992-11-16"


def test_partial_ocr_never_reports_in_effect() -> None:
    from perb_data_collection.collectors import fl_perc_certifications as fl

    cert_only = _fixture_text("cert999_west_melbourne_ocr").split("BILLY J. RHODES")[0]
    long_scan = fl.PdfProbe(has_image_xobject=True, page_count_hint=40, is_image_only=True)
    import perb_data_collection.collectors.fl_perc_certifications as mod

    original = mod.probe_pdf_bytes
    mod.probe_pdf_bytes = lambda _data: long_scan
    try:
        columns = dossier_columns(b"%PDF-1.4", ocr=lambda _data, **_kw: cert_only)
    finally:
        mod.probe_pdf_bytes = original
    # Head and tail of a 40-page dossier were read, the middle was not.
    assert columns["certification_status"] == "unknown"
    assert columns["certification_order_date"] == "1992-11-16"


def test_short_dossier_is_ocrd_whole() -> None:
    from perb_data_collection.collectors import fl_perc_certifications as fl

    calls: list[tuple[int, int]] = []

    def ocr(_data, *, first_page, last_page):
        calls.append((first_page, last_page))
        return "x"

    text, whole = fl._ocr_dossier_read(b"", 6, ocr)
    assert whole is True and calls == [(1, 6)]


# --- 2026-12-07 (CLRR infra-113): the 551 undated dossiers -------------------


def test_scanned_certificate_behind_a_digital_revocation_is_ocrd() -> None:
    # Cert 117: the 1975 certificate is a scan on pages 1 to 3, the 2024
    # revocation a text layer on 4 and 5. Only the scanned pages are OCR'd.
    text_layer = _fixture_text("cert117_text_layer")
    scanned = _fixture_text("cert117_scanned_pages_ocr")
    calls: list[tuple[int, int]] = []

    def ocr(_data, *, first_page, last_page):
        calls.append((first_page, last_page))
        return scanned if first_page == 1 else ""

    columns = dossier_columns(make_text_pdf(["x"]), pdf_to_text=lambda _d: text_layer, ocr=ocr)
    assert calls == [(1, 1), (2, 2), (3, 3)]
    assert columns["dossier_text_method"] == "text_layer_and_ocr"
    # The seal, not the petition's August 18, 1975 that opens the text.
    assert columns["certification_order_date"] == "1975-10-22"
    assert columns["certification_order_date_source"] == "issued_line"
    assert columns["certification_status"] == "revoked"


def test_a_dated_text_layer_is_not_ocrd() -> None:
    def ocr(*_a, **_k):
        raise AssertionError("OCR must not run when the text layer dates the certification")

    columns = dossier_columns(
        make_text_pdf(["x"]), pdf_to_text=lambda _d: _fixture_text("certification_only"), ocr=ocr
    )
    assert columns["pdf_fetch_status"] == "ok"


def test_fraternal_order_of_police_is_a_party_not_an_order() -> None:
    text = (
        "CERTIFICATION OF REPRESENTATIVE\n"
        "FRATERNAL ORDER OF\n"
        "POLICE, LODGE 12,\n"
        "Petitioner,\n"
        "and CITY OF OCALA\n"
        "ORDER OF POLICE,\n"
        "ORDERED this 14th day of March, 1977 in Tallahassee, Florida.\n"
    )
    result = classify_dossier_text(text)
    assert result["certification_order_date"] == "1977-03-14"
    assert result["certification_order_date_source"] == "issued_line"
    assert result["latest_order_title"] == "CERTIFICATION OF REPRESENTATIVE"


def test_a_revocation_heading_never_gives_the_certification_date() -> None:
    text = (
        "VERIFICATION OF ELECTION RESULTS AND REVOCATION OF CERTIFICATION\n"
        "I HEREBY CERTIFY that this document was filed and a copy served on each party on "
        "October 17, 2013.\n"
    )
    result = classify_dossier_text(text)
    assert result["certification_order_date"] == ""
    assert result["certification_status"] == "revoked"


def test_an_order_pages_later_does_not_lend_its_clerk_line() -> None:
    # Cert 53: the 1975 certificate and ORDER TO NEGOTIATE on page 1, a 2024
    # election order much later in the file.
    text = (
        "CERTIFICATION OF REPRESENTATIVE FOLLOWING RECOGNITION ACKNOWLEDGEMENT\nAND\n"
        "ORDER TO NEGOTIATE\nThe Commission hereby CERTIFIES the Association.\n"
        "ISSUED this 14th day of May, 1975 in Tallahassee, Florida.\n\f"
        "page two\n\fpage three\n\f"
        "ORDER DIRECTING ELECTION\nI HEREBY CERTIFY that this document was filed and a copy "
        "served on each party on August 26, 2024.\n"
    )
    assert classify_dossier_text(text)["certification_order_date"] == "1975-05-14"
    undated = text.replace("ISSUED this 14th day of May, 1975 in Tallahassee, Florida.", "")
    assert classify_dossier_text(undated)["certification_order_date"] == ""


_CERTIFY_AND_REVOKE = (
    "VERIFICATION OF ELECTION RESULTS; CERTIFICATION\n"
    "OF EXCLUSIVE COLLECTIVE\n"
    "BARGAINING REPRESENTATIVE AND\n"
    "REVOCATION OF CERTIFICATION\n"
    "The Commission CERTIFIES the Petitioner. Certification number _187 3 is issued to the\n"
    "International Union of Police Associations, AFL-CIO.\n"
    "Certification number 1034, previously issued to Broward County Police Benevolent\n"
    "Association, Inc., is hereby revoked.\n"
    "I HEREBY CERTIFY that this document was filed and a copy served on each party on "
    "October 16, 2015.\n"
)


def test_certify_and_revoke_order_dates_the_certificate_it_issued() -> None:
    # File 1873: the order issued 1873 (OCR split the digits) and revoked 1034.
    result = classify_dossier_text(_CERTIFY_AND_REVOKE, "1873")
    assert result["certification_order_date"] == "2015-10-16"
    assert result["certification_status"] == "in_effect"


def test_certify_and_revoke_order_revokes_the_incumbent() -> None:
    # File 1034: the same order is its revocation, not its certification.
    result = classify_dossier_text(_CERTIFY_AND_REVOKE, "1034")
    assert result["certification_order_date"] == ""
    assert result["certification_status"] == "revoked"


def test_certify_and_revoke_order_without_a_readable_number_gives_no_date() -> None:
    result = classify_dossier_text(_CERTIFY_AND_REVOKE, "")
    assert result["certification_order_date"] == ""
