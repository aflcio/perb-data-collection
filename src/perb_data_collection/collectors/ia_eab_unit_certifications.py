"""Iowa EAB public unit-certification listings.

WHAT THIS FILE IS FOR
---------------------
SuPERB's Blazor document search is broken from this host. The Employment Appeal
Board instead publishes unit-certification PDFs as paginated Drupal teasers under
six employer-type paths (cities, counties, K-12, AEAs, CCs, state).

Analogous to ME MLRB's HTML index: the listing title already carries employer,
union, and an optional unit parenthetical (media id = stable key). The listing
prints no date, so each linked PDF is read for the order's own date: the text
layer when there is one, otherwise OCR (most are scans). The board signs every
order "Dated at Des Moines, Iowa, this 28th day of July, 2009"; orders filed
through SuPERB also carry an "Electronically Filed 2017-09-26" stamp, used only
when the signed line cannot be read. Then shared state-PERB ACE (GeoCensus) runs
on Iowa city + state.
"""

from __future__ import annotations

import logging
import math
import re
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import urljoin

from perb_data_collection.csv_io import write_wide_csv
from perb_data_collection.dates import MONTHS, bounded, date_after
from perb_data_collection.http import fetch_document_bytes, fetch_url, strip_html_text
from perb_data_collection.pdf_probe import extract_text, ocr_pdf, probe_pdf_bytes

logger = logging.getLogger(__name__)

FLOW_NAME = "IA EAB Unit Certifications Flow"
REPORT_PREFIX = "ia_eab_unit_certifications"
AGENCY_CODE = "IA_EAB"
BASE_URL = "https://eab.iowa.gov"
HUB_URL = f"{BASE_URL}/public-collective-bargaining/unit-certifications"

# Path → employer_type label stored on wide rows.
LISTING_SECTIONS: tuple[tuple[str, str], ...] = (
    ("/cities", "cities"),
    ("/counties", "counties"),
    ("/k-12-schools", "k12_schools"),
    ("/area-education-agencies-aeas", "area_education_agencies"),
    ("/community-colleges-ccs", "community_colleges"),
    ("/state", "state"),
)

WIDE_FIELDNAMES: tuple[str, ...] = (
    "row_key",
    "source_agency_code",
    "media_id",
    "canonical_case_type",
    "native_case_type",
    "employer_type",
    "employer_name",
    "union_name",
    "bargaining_unit_name",
    "document_title",
    "jurisdiction_city",
    "jurisdiction_state",
    "employer_street",
    "employer_zip",
    "pdf_url",
    "source_page_url",
    "source_url",
    "scraped_at",
    # Read from the PDF (2026-12-07, CLRR infra-113). Trailing, so the loader
    # adds them to the table without disturbing the columns before them.
    "order_date",
    "order_date_raw",
    "order_date_precision",
    "order_date_source",
    "order_title",
    "case_number",
    "document_text_method",
    "pdf_fetch_status",
)

DOCUMENT_COLUMNS: tuple[str, ...] = WIDE_FIELDNAMES[WIDE_FIELDNAMES.index("order_date") :]

# Why a row has no order_date, one value per row (dbt reads it).
FETCH_OK = "ok"
FETCH_FAILED = "fetch_failed"
FETCH_UNREADABLE = "unreadable_bytes"
FETCH_OCR_UNAVAILABLE = "image_only_ocr_unavailable"
FETCH_DATE_NOT_MATCHED = "date_not_matched"

# A text layer this short is a cover stamp over a scan ("Electronically Filed
# 2017-11-07 PERB BU-0675"), not the order.
_MIN_TEXT_CHARS = 400
# Most orders are one page; amendments run to six, signed on the last.
_OCR_HEAD_PAGES = 2
_OCR_TAIL_PAGES = 2

# OCR reads "Iowa" as "lowa" and "Towa"; the anchor needs only "dated".
# Orders before about 1990 open "NOW, on this 18th day of December, 1989".
_SIGNED_ANCHORS = (
    r"\bDATED\s+(?:at|this)\b",
    r"\bIssued\s+at\b",
    r"\bNOW,?\s+on\s+this\b",
)
# A handwritten day OCR cannot read ("this GO day of September, 1995") still
# leaves the month: kept at month precision rather than dropped.
_MONTH_ONLY_RE = re.compile(
    r"\bday\s+of\s+(?P<month>" + "|".join(MONTHS) + r")\.?,?\s+(?P<year>(?:19|20)\d\d)\b",
    re.I,
)
_EFILED_RE = re.compile(
    r"Electronically\s+Filed\s*(?P<date>(?:19|20)\d\d-\d\d-\d\d)", re.I
)
_CASE_NO_RE = re.compile(r"\bCASE\s+NO\.?\s*:?\s*(?P<num>\d{3,6})\b", re.I)
_ORDER_TITLE_RE = re.compile(
    r"^[ \t]*(?P<title>(?:ORDER\s+OF\s+CERTIFICATION|AMENDMENT\s+OF\s+BARGAINING\s+UNIT"
    r"(?:\s+AND\s+CERTIFICATION)?|ORDER\s+AMENDING\s+[A-Z ]+|CERTIFICATION\s+OF\s+[A-Z ]+|"
    r"ORDER\s+[A-Z ]*CERTIFICATION[A-Z ]*))[ \t]*$",
    re.M,
)

_TOTAL_RE = re.compile(
    r"Displaying\s+\d+\s*-\s*\d+\s+of\s+(\d+)\s+results",
    flags=re.I,
)
_ITEM_RE = re.compile(
    r'<a[^>]+href="(/media/(\d+)/download(?:\?inline)?)"[^>]*>'
    r".*?<h2>\s*(.*?)\s*</h2>",
    flags=re.I | re.S,
)
_PAGESIZE = 20

def _absolute_url(href: str) -> str:
    return urljoin(BASE_URL + "/", href)

def listing_total(html: str) -> int:
    match = _TOTAL_RE.search(html)
    if not match:
        raise RuntimeError("Iowa EAB listing missing 'Displaying N - M of T results'")
    return int(match.group(1))

def parse_listing_items(html: str) -> list[tuple[str, str, str]]:
    """Return [(media_id, pdf_path, raw_title), ...] from one listing page."""
    items: list[tuple[str, str, str]] = []
    for match in _ITEM_RE.finditer(html):
        pdf_path = match.group(1)
        media_id = match.group(2)
        title = strip_html_text(match.group(3))
        title = re.sub(r"\.pdf\s*$", "", title, flags=re.I).strip()
        if not title:
            continue
        items.append((media_id, pdf_path, title))
    return items

def _parties_from_title(title: str) -> tuple[str, str, str]:
    """Split '{Employer} and {Union} ({Unit})' listing titles."""
    cleaned = re.sub(r"\.pdf\s*$", "", title.strip(), flags=re.I).strip()
    unit = ""
    paren = re.search(r"\(([^)]+)\)\s*$", cleaned)
    if paren:
        unit = paren.group(1).strip()
        cleaned = cleaned[: paren.start()].strip()

    if " and " in cleaned:
        employer, union = cleaned.split(" and ", 1)
        return employer.strip(), union.strip(), unit
    return cleaned, "", unit

def _jurisdiction_city(employer_name: str, *, employer_type: str) -> str:
    name = employer_name.strip()
    if not name:
        return ""
    if employer_type == "state":
        return "Des Moines"
    name = re.sub(r"^(City|Town|Village)\s+of\s+", "", name, flags=re.I)
    name = re.sub(r"\s+County(\s+.*)?$", " County", name, flags=re.I)
    # "Adel" / "Akron" / school district names — first clause before comma.
    return name.split(",")[0].strip()[:80]

def parse_listing_title(
    *,
    media_id: str,
    title: str,
    pdf_url: str,
    listing_url: str,
    employer_type: str,
    scraped_at: str,
) -> dict[str, str]:
    clean_title = re.sub(r"\.pdf\s*$", "", title.strip(), flags=re.I).strip()
    employer_name, union_name, bargaining_unit = _parties_from_title(clean_title)
    return {
        "row_key": f"{AGENCY_CODE}:{media_id}",
        "source_agency_code": AGENCY_CODE,
        "media_id": media_id,
        "canonical_case_type": "CERTIFICATION",
        "native_case_type": "UNIT_CERTIFICATION",
        "employer_type": employer_type,
        "employer_name": employer_name,
        "union_name": union_name,
        "bargaining_unit_name": bargaining_unit,
        "document_title": clean_title,
        "jurisdiction_city": _jurisdiction_city(
            employer_name, employer_type=employer_type
        ),
        "jurisdiction_state": "IA",
        "employer_street": "",
        "employer_zip": "",
        "pdf_url": pdf_url,
        "source_page_url": listing_url,
        "source_url": pdf_url,
        "scraped_at": scraped_at,
        **{column: "" for column in DOCUMENT_COLUMNS},
    }

def parse_order_text(text: str) -> dict[str, str]:
    """The order's own date, title and case number from its text.

    The signed "Dated at ... this 28th day of July, 2009" line wins; the
    SuPERB filing stamp is the fallback (it can trail the signature by a month).
    """
    out = {
        "order_date": "",
        "order_date_raw": "",
        "order_date_precision": "",
        "order_date_source": "",
        "order_title": "",
        "case_number": "",
    }
    if not text:
        return out
    # Typewritten orders space the comma off: "this 20th day of August , 1980".
    text = re.sub(r"[ \t]+,", ",", text)
    signed = date_after(text, _SIGNED_ANCHORS, window=120)
    if signed:
        out["order_date"], out["order_date_raw"] = signed.iso, signed.raw
        out["order_date_precision"] = signed.precision
        out["order_date_source"] = "dated_at"
        return _with_title_and_case(out, text)
    for anchor in _SIGNED_ANCHORS:
        found = list(re.finditer(anchor, text, flags=re.I))
        month = _MONTH_ONLY_RE.search(text[found[-1].end() : found[-1].end() + 120]) if found else None
        if month and bounded(int(month.group("year"))):
            month_no = MONTHS[month.group("month").lower()]
            out["order_date"] = f"{int(month.group('year')):04d}-{month_no:02d}-01"
            out["order_date_raw"] = month.group(0)
            out["order_date_precision"] = "month"
            out["order_date_source"] = "dated_at"
            return _with_title_and_case(out, text)
    stamp = _EFILED_RE.search(text)
    if stamp:
        try:
            value = date.fromisoformat(stamp.group("date"))
        except ValueError:
            value = None
        if value and date(1974, 1, 1) <= value <= date.today():
            out["order_date"], out["order_date_raw"] = value.isoformat(), stamp.group(0)
            out["order_date_precision"] = "day"
            out["order_date_source"] = "electronically_filed"
    return _with_title_and_case(out, text)


def _with_title_and_case(out: dict[str, str], text: str) -> dict[str, str]:
    title = _ORDER_TITLE_RE.search(text)
    if title:
        out["order_title"] = re.sub(r"\s+", " ", title.group("title")).strip()[:120]
    case = _CASE_NO_RE.search(text)
    if case:
        out["case_number"] = case.group("num")
    return out


def document_columns(
    data: bytes,
    *,
    pdf_to_text: Any = None,
    ocr: Any = ocr_pdf,
) -> dict[str, str]:
    """Read one certification PDF into the trailing document columns."""
    columns = {column: "" for column in DOCUMENT_COLUMNS}
    probe = probe_pdf_bytes(data)
    if probe.is_image_only is None:
        columns["pdf_fetch_status"] = FETCH_UNREADABLE
        return columns

    text = "" if probe.is_image_only else (pdf_to_text or extract_text)(data)
    method = "text_layer"
    parsed = parse_order_text(text)
    # A short text layer is the SuPERB stamp over a scan: OCR it even when the
    # stamp gave a filing date, because the signed date is the order's own.
    signed = parsed["order_date_source"] == "dated_at"
    if not signed and len(re.sub(r"\s+", "", text)) < _MIN_TEXT_CHARS:
        if ocr is None:
            columns["pdf_fetch_status"] = FETCH_OCR_UNAVAILABLE
            columns.update({k: v for k, v in parsed.items() if v})
            return columns
        pages = probe.page_count_hint or 1
        scanned = ocr(data, first_page=1, last_page=min(pages, _OCR_HEAD_PAGES))
        if scanned is None:
            columns["pdf_fetch_status"] = FETCH_OCR_UNAVAILABLE
            columns.update({k: v for k, v in parsed.items() if v})
            return columns
        if pages > _OCR_HEAD_PAGES and not parse_order_text(scanned)["order_date"]:
            tail_from = max(_OCR_HEAD_PAGES + 1, pages - _OCR_TAIL_PAGES + 1)
            scanned += "\f" + (ocr(data, first_page=tail_from, last_page=pages) or "")
        method = "ocr"
        # The cover stamp's text layer can still carry the filing date.
        merged = parse_order_text(scanned)
        for key, value in parsed.items():
            if not merged[key] and value:
                merged[key] = value
        if parsed["order_date"] and merged["order_date_source"] != "dated_at":
            date_keys = ("order_date", "order_date_raw", "order_date_precision", "order_date_source")
            merged.update({k: parsed[k] for k in date_keys})
        parsed = merged

    columns.update(parsed)
    columns["document_text_method"] = method
    columns["pdf_fetch_status"] = FETCH_OK if parsed["order_date"] else FETCH_DATE_NOT_MATCHED
    return columns


def read_documents(
    rows: list[dict[str, str]],
    *,
    fetch_pdf: Any = None,
    pdf_to_text: Any = None,
    ocr: Any = ocr_pdf,
    delay_seconds: float = 0.25,
) -> dict[str, int]:
    """Fetch and read each row's PDF, in place. One bad PDF never ends the run."""
    fetcher = fetch_pdf or fetch_document_bytes
    stats = {"rows": len(rows), "dated": 0, "ocr": 0, "failures": 0}
    for index, row in enumerate(rows, start=1):
        if index % 100 == 0:
            logger.info("IA EAB document pass: %s/%s rows, %s dated", index, len(rows), stats["dated"])
        try:
            data = fetcher(row["pdf_url"], delay_seconds=delay_seconds)
        except Exception as exc:  # noqa: BLE001
            logger.warning("IA EAB PDF fetch failed for media %s: %s", row.get("media_id"), exc)
            row.update({column: "" for column in DOCUMENT_COLUMNS})
            row["pdf_fetch_status"] = FETCH_FAILED
            stats["failures"] += 1
            continue
        row.update(document_columns(data, pdf_to_text=pdf_to_text, ocr=ocr))
        stats["dated"] += bool(row["order_date"])
        stats["ocr"] += row["document_text_method"] == "ocr"
    logger.info("IA EAB document pass complete: %s", stats)
    return stats


def scrape_section(
    path: str,
    employer_type: str,
    *,
    delay_seconds: float,
    fetch_html: Any,
    scraped_at: str,
) -> tuple[list[dict[str, str]], int]:
    """Scrape one employer-type listing; return (rows, reported_total)."""
    listing_url = _absolute_url(path.lstrip("/"))
    first_html = fetch_html(listing_url, delay_seconds=delay_seconds)
    total = listing_total(first_html)
    page_count = max(1, math.ceil(total / _PAGESIZE))

    rows: list[dict[str, str]] = []
    seen_media: set[str] = set()

    for page in range(page_count):
        html = (
            first_html
            if page == 0
            else fetch_html(f"{listing_url}?page={page}", delay_seconds=delay_seconds)
        )
        for media_id, pdf_path, title in parse_listing_items(html):
            if media_id in seen_media:
                continue
            seen_media.add(media_id)
            pdf_url = _absolute_url(pdf_path)
            rows.append(
                parse_listing_title(
                    media_id=media_id,
                    title=title,
                    pdf_url=pdf_url,
                    listing_url=listing_url,
                    employer_type=employer_type,
                    scraped_at=scraped_at,
                )
            )

    if total and abs(len(rows) - total) > max(2, total // 50):
        raise RuntimeError(
            f"Iowa EAB {path}: expected ~{total} rows, scraped {len(rows)}"
        )
    return rows, total

def scrape_unit_certifications(
    *,
    delay_seconds: float = 0.25,
    fetch_html: Any = None,
    sections: tuple[tuple[str, str], ...] | None = None,
    read_pdfs: bool = True,
    fetch_pdf: Any = None,
    ocr: Any = ocr_pdf,
) -> list[dict[str, str]]:
    fetcher = fetch_html or fetch_url
    scraped_at = datetime.now(UTC).replace(microsecond=0).isoformat()
    selected = sections or LISTING_SECTIONS

    all_rows: list[dict[str, str]] = []
    seen: set[str] = set()
    reported_total = 0

    for path, employer_type in selected:
        section_rows, section_total = scrape_section(
            path,
            employer_type,
            delay_seconds=delay_seconds,
            fetch_html=fetcher,
            scraped_at=scraped_at,
        )
        reported_total += section_total
        for row in section_rows:
            if row["media_id"] in seen:
                continue
            seen.add(row["media_id"])
            all_rows.append(row)

    if not all_rows:
        raise RuntimeError(f"Iowa EAB unit certifications scraped 0 rows from {HUB_URL}")

    all_rows.sort(key=lambda row: (row["employer_type"], int(row["media_id"])))
    if read_pdfs:
        read_documents(all_rows, fetch_pdf=fetch_pdf, ocr=ocr, delay_seconds=delay_seconds)
    return all_rows

def scrape_to_wide_csv(csv_path: Any, *, delay_seconds: float = 0.25) -> int:
    rows = scrape_unit_certifications(delay_seconds=delay_seconds)
    return write_wide_csv(rows, csv_path, fieldnames=WIDE_FIELDNAMES)

