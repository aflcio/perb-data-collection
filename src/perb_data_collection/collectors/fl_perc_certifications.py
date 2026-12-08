"""Florida PERC certification registry → employer ACE (GeoCensus) → Redshift.

WHAT THIS FILE IS FOR
---------------------
Harvest the public "Search for PERC Certifications" results grid at
perc.myflorida.com. Empty attribute searches are rejected, so we pull high-yield
substring queries (Union=a, Employer=a/e), merge on certification number, fill
gaps with CertNo= GETs, then probe a short range past the observed max for new
IDs. Listing rows already carry employer/union for ACE.

A second pass then reads each row's certification dossier PDF. The grid says
nothing about whether a certification is still in force, and about 37.8% of the
readable dossiers close with an order revoking it, so the grid alone reports
every certification as current. The dossier pass also decides readability from
the PDF bytes rather than from the file name.

Note: this engineering host often cannot curl perc.myflorida.com; Prefect workers
are assumed able to reach it.
"""

from __future__ import annotations

import http.client
import inspect
import logging
import re
import socket
import time
import urllib.error
from datetime import UTC, date, datetime
from html import unescape
from typing import Any, Callable
from urllib.parse import urlencode, urljoin, unquote

from perb_data_collection.csv_io import write_wide_csv
from perb_data_collection.dates import date_after, find_dates
from perb_data_collection.http import BROWSER_HEADERS, fetch_bytes, fetch_document_bytes, strip_html_text
from perb_data_collection.pdf_probe import PdfProbe, extract_text, ocr_pdf, probe_pdf_bytes

logger = logging.getLogger(__name__)

FLOW_NAME = "FL PERC Certifications Flow"
REPORT_PREFIX = "fl_perc_certifications"
AGENCY_CODE = "FL_PERC"
BASE_URL = "https://perc.myflorida.com"
SEARCH_URL = f"{BASE_URL}/co/certfilter.aspx"
RESULTS_PATH = "/co/certResults.aspx"

# High-yield substring queries (empty Union+Employer is rejected by PERC).
BULK_QUERIES: tuple[tuple[str, str], ...] = (
    ("Union", "a"),
    ("Employer", "a"),
    ("Employer", "e"),
)

# How far past observed max(cert) to probe with CertNo= GETs.
GAP_PROBE_AHEAD = 50

# perc.myflorida.com renders large ASP.NET grids slowly and sometimes stalls;
# the bulk Union=/Employer= queries need a much longer timeout than the
# default fetch_url/fetch_bytes 120s, plus a retry with backoff.
GRID_TIMEOUT_SECONDS = 600
GRID_ATTEMPTS = 3
_GRID_BACKOFF_SECONDS: tuple[float, ...] = (5, 20, 60)

# The dossier PDF fetch is a single small file; fail faster and retry less.
DOSSIER_TIMEOUT_SECONDS = 180
DOSSIER_ATTEMPTS = 2
_DOSSIER_BACKOFF_SECONDS: tuple[float, ...] = (2.0,)

_RETRYABLE_EXCEPTIONS: tuple[type[BaseException], ...] = (
    TimeoutError,
    socket.timeout,
    urllib.error.URLError,
    http.client.HTTPException,
    ConnectionError,
)


def _accepts_timeout_kwarg(fetcher: Callable[..., Any]) -> bool:
    """Best-effort check for whether ``fetcher`` takes a ``timeout=`` kwarg."""
    try:
        signature = inspect.signature(fetcher)
    except (TypeError, ValueError):
        # Builtins / C callables without an introspectable signature: assume
        # yes and let the TypeError fallback in `_fetch_grid_html` handle it.
        return True
    parameters = signature.parameters
    if "timeout" in parameters:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())


def _fetch_grid_html(
    fetcher: Callable[..., Any],
    url: str,
    *,
    delay_seconds: float,
    timeout_seconds: int = GRID_TIMEOUT_SECONDS,
    attempts: int = GRID_ATTEMPTS,
    backoff_seconds: tuple[float, ...] = _GRID_BACKOFF_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> Any:
    """Call ``fetcher(url, ...)`` with a long timeout and retry/backoff.

    Passes ``timeout=timeout_seconds`` to ``fetcher`` when it accepts one
    (checked via signature inspection, with a ``TypeError`` fallback for
    fetchers whose signature cannot be introspected). Retries on timeouts and
    other transient network errors, sleeping ``backoff_seconds[attempt]``
    (clamped to the last entry) between attempts. Re-raises after the last
    attempt with a message naming the URL and the attempt count.
    """
    supports_timeout = _accepts_timeout_kwarg(fetcher)
    last_exc: BaseException | None = None

    for attempt in range(1, attempts + 1):
        try:
            if supports_timeout:
                try:
                    return fetcher(url, delay_seconds=delay_seconds, timeout=timeout_seconds)
                except TypeError:
                    # Signature check said yes but the call itself rejected
                    # `timeout`; fall back for this and all later attempts.
                    supports_timeout = False
                    return fetcher(url, delay_seconds=delay_seconds)
            return fetcher(url, delay_seconds=delay_seconds)
        except _RETRYABLE_EXCEPTIONS as exc:
            last_exc = exc
            if attempt < attempts:
                backoff = backoff_seconds[min(attempt - 1, len(backoff_seconds) - 1)]
                logger.warning(
                    "FL PERC fetch failed (attempt %s/%s) for %s: %s; retrying in %ss",
                    attempt,
                    attempts,
                    url,
                    exc,
                    backoff,
                )
                sleep(backoff)

    raise RuntimeError(
        f"FL PERC fetch failed for {url} after {attempts} attempts: {last_exc}"
    ) from last_exc

# Sanity floor: Union=a alone returned ~2,175 rows in the 2026-07-19 research pass.
MIN_EXPECTED_ROWS = 1500

PLACEHOLDER_UNIONS = frozenset({"-0-", "0", "-", "n/a", "na", "none"})

# Stable per-cert permalink (bulk Union=/Employer= result pages are not durable).
CERT_RESULTS_URL = f"{BASE_URL}{RESULTS_PATH}"

def cert_permalink(cert_no: str | int) -> str:
    """Return the durable CertNo= results URL for a certification number."""
    return f"{CERT_RESULTS_URL}?{urlencode({'CertNo': str(cert_no)})}"

WIDE_FIELDNAMES: tuple[str, ...] = (
    "row_key",
    "source_agency_code",
    "certification_number",
    "canonical_case_type",
    "native_case_type",
    "employer_name",
    "union_name",
    "jurisdiction_city",
    "jurisdiction_state",
    "employer_street",
    "employer_zip",
    "certification_pdf_url",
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
    "source_page_url",
    "source_url",
    "scraped_at",
)

def _results_url(*, cert_no: int | None = None, union: str = "", employer: str = "") -> str:
    if cert_no is not None:
        return f"{BASE_URL}{RESULTS_PATH}?{urlencode({'CertNo': str(cert_no)})}"
    return f"{BASE_URL}{RESULTS_PATH}?{urlencode({'Union': union, 'Employer': employer})}"

def _absolute_url(href: str) -> str:
    return urljoin(BASE_URL + "/", href.lstrip("/"))

def _is_placeholder_union(union_name: str) -> bool:
    return union_name.strip().lower() in PLACEHOLDER_UNIONS

def _jurisdiction_city(employer_name: str) -> str:
    name = employer_name.strip()
    if not name:
        return ""
    name = re.sub(r",\s*Florida\s*$", "", name, flags=re.I).strip()
    return name.split(",")[0].strip()[:80]

def parse_certification_table(html: str, *, scraped_at: str, source_page_url: str = "") -> list[dict[str, str]]:
    """Parse the ASP.NET `#gridCases` results table into wide-row dicts.

    ``source_page_url`` is the scrape origin (bulk or CertNo query). It is not
    stored — each row uses ``cert_permalink(cert_no)`` as the durable link.
    """
    _ = source_page_url
    table_match = re.search(
        r'<table[^>]*id=["\']gridCases["\'][^>]*>(.*?)</table>',
        html,
        flags=re.I | re.S,
    )
    if not table_match:
        return []

    rows: list[dict[str, str]] = []
    for row_html in re.findall(r"<tr[^>]*>(.*?)</tr>", table_match.group(1), flags=re.I | re.S):
        if re.search(r"<th\b", row_html, flags=re.I):
            continue
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row_html, flags=re.I | re.S)
        if len(cells) < 3:
            continue

        cert_raw = strip_html_text(cells[0])
        if not re.fullmatch(r"\d+", cert_raw):
            continue
        cert_no = cert_raw
        union_name = strip_html_text(cells[1])
        employer_name = strip_html_text(cells[2]) if len(cells) > 2 else ""

        href_match = re.search(r'href="([^"]+)"', cells[3] if len(cells) > 3 else row_html, flags=re.I)
        pdf_url = ""
        pdf_file = ""
        if href_match:
            href = unescape(href_match.group(1).strip())
            pdf_url = _absolute_url(href)
            file_match = re.search(r"[?&]File=([^&]+)", href, flags=re.I)
            if not file_match:
                file_match = re.search(r"[?&]File=([^&]+)", pdf_url, flags=re.I)
            if file_match:
                pdf_file = unquote(file_match.group(1))

        has_employer = bool(employer_name.strip()) and not _is_placeholder_union(union_name)
        permalink = cert_permalink(cert_no)
        rows.append(
            {
                "row_key": f"{AGENCY_CODE}:{cert_no}",
                "source_agency_code": AGENCY_CODE,
                "certification_number": cert_no,
                "canonical_case_type": "CERTIFICATION",
                "native_case_type": "CERTIFICATION",
                "employer_name": employer_name,
                "union_name": "" if _is_placeholder_union(union_name) else union_name,
                "jurisdiction_city": _jurisdiction_city(employer_name) if has_employer else "",
                "jurisdiction_state": "FL" if has_employer else "",
                "employer_street": "",
                "employer_zip": "",
                "certification_pdf_url": pdf_url,
                "pdf_file_name": pdf_file,
                "is_image_only": "",
                "text_chars": "",
                "certification_status": "",
                "latest_order_title": "",
                "latest_order_date": "",
                "revocation_signal": "",
                "certification_order_date": "",
                "certification_order_date_source": "",
                "dossier_text_method": "",
                # Empty until the dossier pass runs: "not measured".
                "pdf_fetch_status": "",
                # Always the CertNo= page — never the bulk Union=/Employer= result URL.
                "source_page_url": permalink,
                "source_url": pdf_url or permalink,
                "scraped_at": scraped_at,
            }
        )
    return rows

def _merge_rows(into: dict[str, dict[str, str]], rows: list[dict[str, str]]) -> None:
    for row in rows:
        key = row["certification_number"]
        existing = into.get(key)
        if existing is None:
            into[key] = row
            continue
        # Prefer the row with a non-blank employer, then non-blank PDF.
        if not existing["employer_name"] and row["employer_name"]:
            into[key] = row
        elif not existing["certification_pdf_url"] and row["certification_pdf_url"]:
            into[key] = row

# --------------------------------------------------------------------------
# Dossier pass: is the PDF readable, and is the certification still in effect?
# --------------------------------------------------------------------------
#
# The linked PDF is not a single order. It is the dossier for one certification
# number: a stack of orders filed over the years, oldest first. So the LAST
# order in the document decides the current status, and the first
# certification-type order gives the date the certification was issued.

STATUS_IN_EFFECT = "in_effect"
STATUS_REVOKED = "revoked"
STATUS_UNKNOWN = "unknown"

# Case-insensitive. Order matters only for which phrase is reported.
REVOCATION_PATTERNS: tuple[tuple[str, str], ...] = (
    ("revoking_certification", r"REVOKING\s+CERTIFICATION"),
    # "VERIFICATION OF ELECTION RESULTS AND REVOCATION OF CERTIFICATION", the
    # order a decertification election ends in (cert 999, RD-93-016). OCR can
    # put a stray caption character between the words.
    ("revocation_of_certification", r"REVOCATION\s+OF\b[^.]{0,80}?\bCERTIFICATION"),
    ("hereby_revoked", r"is\s+hereby\s+REVOKED"),
    ("certification_revoked", r"certification[^.\n]{0,120}?\bis\s+revoked\b"),
    ("disclaim_granted", r"petition\s+to\s+disclaim\s+interest\s+is\s+GRANTED"),
    ("disclaimer_of_interest", r"disclaimer\s+of\s+interest"),
    ("decertification", r"decertif"),
)

_REVOCATION_RES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(pattern, re.I)) for name, pattern in REVOCATION_PATTERNS
)

_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11,
    "december": 12,
}

_MONTH_DATE_RE = re.compile(
    r"\b(" + "|".join(_MONTHS) + r")\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b",
    re.I,
)
_NUMERIC_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")

# An order heading is an ALL-CAPS line naming an order or a certification.
_ORDER_TITLE_RE = re.compile(
    r"^[^a-z\n]*\b(?:ORDER|CERTIFICATION)\b[^a-z\n]*$",
    re.M,
)

_CERTIFYING_TITLE_RE = re.compile(r"REVO[KC]|AMEND|DISCLAIM|DECERTIF|DISMISS|PETITION", re.I)

# Caption lines that name a party, not an order: "FRATERNAL ORDER OF POLICE,"
# split over lines reads as "FRATERNAL ORDER OF" and "ORDER OF POLICE,". As a
# heading it ended the certification's section before its date and became the
# "latest order" (certs 83, 1340, 1464).
_CAPTION_LINE_RE = re.compile(
    r"FRATERNAL|\bORDER\s+OF\s+POLICE\b",
    re.I,
)


def _is_certifying(title: str) -> bool:
    return "CERTIFICATION" in title.upper() and not _CERTIFYING_TITLE_RE.search(title)


def _clean_title(line: str) -> str:
    return re.sub(r"\s+", " ", line).strip(" .:_-")[:120]


def _parse_dates(text: str) -> list[date]:
    """Every day-precision date in ``text``, in order.

    Shared with the other collectors: "Month D, YYYY", "MM/DD/YYYY" and the
    ordinal forms orders are sealed with ("14th day of June, 2011", "this
    seventeenth day of March"), bounded to a plausible year.
    """
    return [date.fromisoformat(hit.iso) for hit in find_dates(text)]


# "I HEREBY CERTIFY that this document was filed and a copy served on each
# party on June 14, 2011." -- the order's own filing date. When the clerk left
# it blank (cert 999, 1992: "served on each party on , 1992"), the first date
# in the order is usually the election date, and is labelled as such.
_FILED_SERVED_RE = re.compile(
    r"filed\s+and\s+a\s+copy\s+served\s+on\s+each\s+party\s+on\s+(?P<tail>.{0,60})",
    re.I | re.S,
)


# The 1970s and 1980s certificates are sealed "ORDERED this 22 day of October,
# 1975" and "ISSUED this 5th day of November, 1975": the order's own date,
# where the first date in the body is the petition's (cert 117: August 18, 1975).
_CERTIFICATE_PAGES = 3
_HEADING_CONTINUATION_CHARS = 200
_HEADING_CONTINUATION_RE = re.compile(r"(?:AND\s+)?REVOCATION\s+OF\s+CERTIFICATION\b", re.I)


def _certificate_number_re(cert_no: str) -> str:
    # OCR can split the digits: "Certification number 187 3 is issued".
    return r"\s?".join(re.escape(digit) for digit in cert_no)


def _issuing_order_role(body: str, cert_no: str) -> str:
    """What a certify-and-revoke order does to this dossier's certificate.

    "Certification number 1873 is issued to ... Certification number 1034,
    previously issued to ..., is hereby revoked." In file 1873 the order issued
    the certificate; in file 1034 it revoked it. Only the numbers tell them
    apart. Returns "issues", "revokes" or "" when the number is not found.
    """
    if not cert_no or not cert_no.isdigit():
        return ""
    number = _certificate_number_re(cert_no)
    flat = re.sub(r"\s+", " ", body)
    # The number is often typed into a blank: "Certification number _1377".
    label = r"Certification\s+(?:number|no\.?)\s*[_#]*\s*"
    if re.search(label + number + r"\s+is\s+issued", flat, re.I):
        return "issues"
    if re.search(label + number + r"\b,?\s+previously\s+issued[^.]{0,240}?revoked", flat, re.I):
        return "revokes"
    return ""


def _certify_and_revoke_orders(
    sections: list[dict[str, Any]], cert_no: str
) -> dict[int, str]:
    """Section index -> role, for both halves of each certify-and-revoke heading.

    "VERIFICATION OF ELECTION RESULTS; CERTIFICATION OF EXCLUSIVE COLLECTIVE
    BARGAINING REPRESENTATIVE AND / REVOCATION OF CERTIFICATION" is one order
    whose heading wraps, so it splits into two sections.
    """
    roles: dict[int, str] = {}
    for index in range(len(sections) - 1):
        head, tail = sections[index], sections[index + 1]
        if (
            _is_certifying(str(head["title"]))
            and len(str(head["body"])) < _HEADING_CONTINUATION_CHARS
            and _HEADING_CONTINUATION_RE.match(str(tail["title"]))
        ):
            role = _issuing_order_role(str(head["body"]) + str(tail["body"]), cert_no)
            roles[index] = roles[index + 1] = role
    return roles
_FIRST_DATE_PAGES = 2
_ISSUED_ANCHORS = (r"\bISSUED\s+this\b", r"\bORDERED\s+this\b", r"\bDONE\s+AND\s+ORDERED\b")


def _certification_date(body: str) -> tuple[date | None, str]:
    filed = _FILED_SERVED_RE.search(body)
    if filed:
        hits = _parse_dates(filed.group("tail"))
        if hits:
            return hits[0], "filed_and_served"
    issued = date_after(body, _ISSUED_ANCHORS, window=80)
    if issued:
        return date.fromisoformat(issued.iso), "issued_line"
    # An unheaded page later in the file (cert 990: a 2025 records memo after
    # the 1992 certificate) is not part of the order: look no further than the
    # order's first pages for its first date.
    hits = _parse_dates("\f".join(body.split("\f")[:_FIRST_DATE_PAGES]))
    if hits:
        return hits[0], "first_date_in_order"
    return None, ""


def find_order_sections(text: str) -> list[dict[str, Any]]:
    """Split a dossier into its stack of orders, oldest first.

    Each section is ``{"title", "body", "date"}`` where ``date`` is the first
    date printed near the heading (in the heading's own section), or ``None``.
    """
    matches = [
        m
        for m in _ORDER_TITLE_RE.finditer(text)
        if len(_clean_title(m.group(0))) >= 5 and not _CAPTION_LINE_RE.search(m.group(0))
    ]
    sections: list[dict[str, Any]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[match.start():end]
        dates = _parse_dates(body)
        sections.append(
            {
                "title": _clean_title(match.group(0)),
                "body": body,
                "date": dates[0] if dates else None,
            }
        )
    return sections


def _revocation_signal(text: str) -> str:
    for _name, pattern in _REVOCATION_RES:
        match = pattern.search(text)
        if match:
            return re.sub(r"\s+", " ", match.group(0)).strip()[:120]
    return ""


def classify_dossier_text(text: str, cert_no: str = "") -> dict[str, str]:
    """Read one dossier's text layer into the five status columns.

    Empty text is ``unknown``: nothing was read, so nothing is claimed.
    ``cert_no`` tells a certify-and-revoke order that issued this certificate
    from one that revoked it.
    """
    blank = {
        "certification_status": STATUS_UNKNOWN,
        "latest_order_title": "",
        "latest_order_date": "",
        "revocation_signal": "",
        "certification_order_date": "",
        "certification_order_date_source": "",
    }
    if not text or not text.strip():
        return blank

    sections = find_order_sections(text)
    paired = _certify_and_revoke_orders(sections, cert_no)
    # The order that issued this certificate revokes another one; its wording
    # says nothing about this certificate's standing (cert 1377).
    issued_here = {index for index, role in paired.items() if role == "issues"}
    signal_text = text
    for index in sorted(issued_here, reverse=True):
        signal_text = signal_text.replace(str(sections[index]["body"]), "\n", 1)

    if sections:
        last = sections[-1]
        latest_title = str(last["title"])
        latest_date = last["date"]
        # The last order decides. Fall back to the whole document only when the
        # closing order says nothing either way, so a revocation recorded in an
        # unheaded addendum is not lost.
        last_signal = "" if len(sections) - 1 in issued_here else _revocation_signal(str(last["body"]))
        signal = last_signal or _revocation_signal(signal_text)
    else:
        latest_title = ""
        latest_date = None
        signal = _revocation_signal(text)

    # A certificate's own section can be a heading and nothing else: the 1975
    # certificates put "ORDER TO NEGOTIATE" right under it, and the seal comes
    # after that. Read on through such orders, up to the next certifying,
    # revoking or amending one.
    cert_dates = []
    for index, section in enumerate(sections):
        if not _is_certifying(str(section["title"])):
            continue
        if index in paired and paired[index] != "issues":
            # The order revoked this certificate (certs 579, 838), or the
            # number could not be read: its date is not the certificate's.
            continue
        body = str(section["body"])
        for later in sections[index + 1 :]:
            title = str(later["title"])
            # "VERIFICATION OF ELECTION RESULTS; CERTIFICATION OF EXCLUSIVE
            # COLLECTIVE BARGAINING REPRESENTATIVE AND / REVOCATION OF
            # CERTIFICATION" is one heading over several lines: the order that
            # issues this certificate and revokes the incumbent's (certs 579,
            # 838, 1173, 1646, 1823, 1873, 1925). Its tail is not a new order.
            if paired.get(index) == "issues" and later is sections[index + 1]:
                body += str(later["body"])
                continue
            if "CERTIFICATION" in title.upper() or _CERTIFYING_TITLE_RE.search(title):
                break
            # Only an order on the certificate's own pages (cert 53: a 2024
            # election order further on must not lend its clerk's line).
            if body.count("\f") >= _CERTIFICATE_PAGES - 1:
                break
            body += str(later["body"])
        cert_dates.append(_certification_date(body))
    cert_dates = [(value, source) for value, source in cert_dates if value is not None]
    first_cert = min(cert_dates, key=lambda pair: pair[0]) if cert_dates else (None, "")

    return {
        "certification_status": STATUS_REVOKED if signal else STATUS_IN_EFFECT,
        "latest_order_title": latest_title,
        "latest_order_date": latest_date.isoformat() if latest_date else "",
        "revocation_signal": signal,
        "certification_order_date": first_cert[0].isoformat() if first_cert[0] else "",
        "certification_order_date_source": first_cert[1],
    }


# Why a row has no certification date, one value per row (dbt reads it):
FETCH_OK = "ok"
FETCH_NO_LINK = "no_link"
FETCH_FAILED = "fetch_failed"
FETCH_UNREADABLE_BYTES = "unreadable_bytes"
FETCH_IMAGE_ONLY_OCR_UNAVAILABLE = "image_only_ocr_unavailable"
FETCH_IMAGE_ONLY_UNREAD = "image_only_unread"
FETCH_NO_CERT_SECTION = "no_certification_section"
FETCH_DATE_NOT_MATCHED = "date_not_matched"

# A dossier is a stack of orders, oldest first, and a revocation can sit
# anywhere after the certification: cert 999 (6 pages) is certified on page 1
# and revoked on page 3. A read that skips pages cannot say a certification is
# still in effect, so a dossier up to OCR_FULL_PAGES long is OCR'd whole, and a
# longer one is read at its head and tail and reported as partial.
OCR_FULL_PAGES = 12
OCR_HEAD_PAGES = 3
OCR_TAIL_PAGES = 4


def _ocr_dossier_read(pdf_bytes: bytes, page_count: int, ocr: Any) -> tuple[str | None, bool]:
    """``(text, covers_whole_document)``; text is None when OCR is unavailable."""
    if page_count and page_count <= OCR_FULL_PAGES:
        return ocr(pdf_bytes, first_page=1, last_page=page_count), True
    if not page_count:
        text = ocr(pdf_bytes, first_page=1, last_page=OCR_FULL_PAGES)
        return text, False
    head = ocr(pdf_bytes, first_page=1, last_page=OCR_HEAD_PAGES)
    if head is None:
        return None, False
    tail = ocr(pdf_bytes, first_page=page_count - OCR_TAIL_PAGES + 1, last_page=page_count) or ""
    return "\f".join(p for p in (head, tail) if p), False


# A page with less text than this in a text-layer dossier is a scan.
_SCANNED_PAGE_CHARS = 100


def _ocr_scanned_pages(pdf_bytes: bytes, text: str, ocr: Any) -> str | None:
    """OCR the scanned pages of a mixed dossier, in place, keeping page order.

    Recent orders carry a text layer and the original certificate is often a
    scan in the same file (cert 117: the 1975 certificate on pages 1 to 3, the
    2024 revocation as text on 4 and 5). Measured 2026-12-07: 9 of 16 sampled
    undated dossiers were mixed. Returns None when there is nothing to OCR or
    OCR is unavailable. pdftotext separates pages with a form feed.
    """
    pages = text.split("\f")
    if pages and not pages[-1].strip():
        pages = pages[:-1]
    scanned = [i for i, page in enumerate(pages) if len(page.strip()) < _SCANNED_PAGE_CHARS]
    if not scanned or len(scanned) == len(pages) or len(scanned) > OCR_FULL_PAGES:
        return None
    for index in scanned:
        read = ocr(pdf_bytes, first_page=index + 1, last_page=index + 1)
        if read is None:
            return None
        pages[index] = read
    return "\f".join(pages)


def _ocr_dossier(pdf_bytes: bytes, page_count: int, ocr: Any) -> str | None:
    return _ocr_dossier_read(pdf_bytes, page_count, ocr)[0]


def dossier_columns(
    pdf_bytes: bytes,
    *,
    pdf_to_text: Any = None,
    ocr: Any = ocr_pdf,
    cert_no: str = "",
) -> dict[str, str]:
    """Probe one dossier PDF and classify it into the landed columns.

    ``pdf_fetch_status`` says why a row has no certification date, so a null
    can be attributed: bytes that are not a PDF, a scan on a host without
    OCR, a scan OCR could not read, a readable dossier with no certification
    order, or one whose certification order carries no date the parser knows.
    """
    # Reading order, not -layout: the caption's ":" column interleaves into
    # the order heading under -layout, so "VERIFICATION OF ELECTION RESULTS AND
    # CERTIFICATION" never reads as a heading. Measured 2026-09-29 on 12
    # text-layer dossiers the classifier missed: -layout dated 0, reading
    # order dated 5.
    extractor = pdf_to_text or (lambda data: extract_text(data, layout=False))
    probe: PdfProbe = probe_pdf_bytes(pdf_bytes)

    columns = {
        "is_image_only": "",
        "text_chars": "",
        "certification_status": STATUS_UNKNOWN,
        "latest_order_title": "",
        "latest_order_date": "",
        "revocation_signal": "",
        "certification_order_date": "",
        "certification_order_date_source": "",
        "dossier_text_method": "",
        "pdf_fetch_status": FETCH_UNREADABLE_BYTES,
    }

    if probe.is_image_only is None:
        # Unreadable bytes: leave readability empty rather than guess.
        return columns

    columns["is_image_only"] = "true" if probe.is_image_only else "false"
    columns["text_chars"] = str(probe.text_chars)
    covers_whole = True
    if probe.is_image_only:
        text, covers_whole = (
            _ocr_dossier_read(pdf_bytes, probe.page_count_hint, ocr) if ocr else (None, False)
        )
        if text is None:
            columns["pdf_fetch_status"] = FETCH_IMAGE_ONLY_OCR_UNAVAILABLE
            return columns
        if not text.strip():
            columns["pdf_fetch_status"] = FETCH_IMAGE_ONLY_UNREAD
            return columns
        columns["dossier_text_method"] = "ocr"
    else:
        text = extractor(pdf_bytes) or ""
        columns["dossier_text_method"] = "text_layer"
        # The legacy 2007 scanning batch (…-031707000000.pdf) carries no font
        # but enough drawing operators that the byte probe does not call it
        # image-only, and pdftotext returns nothing: cert 999 read as "no
        # certification section" although its OCR holds the 1992 certification
        # and the 1994 revocation. An empty text layer is a scan; OCR it.
        # Measured 2026-09-29: 28 of 40 missed dossiers had an empty layer, and
        # OCR gave all 28 a status and 20 a certification date.
        if len(re.sub(r"\s+", "", text)) < 200 and ocr is not None:
            scanned, covers_whole = _ocr_dossier_read(pdf_bytes, probe.page_count_hint, ocr)
            if scanned is None:
                columns["pdf_fetch_status"] = FETCH_IMAGE_ONLY_OCR_UNAVAILABLE
                return columns
            if scanned.strip():
                text = scanned
                columns["dossier_text_method"] = "ocr"
                # The probe saw a font, but the pages are scans.
                columns["is_image_only"] = "true"
        elif ocr is not None and not classify_dossier_text(text, cert_no)["certification_order_date"]:
            merged = _ocr_scanned_pages(pdf_bytes, text, ocr)
            if merged is not None:
                text = merged
                columns["dossier_text_method"] = "text_layer_and_ocr"
    if text.strip():
        columns["text_chars"] = str(len(text.strip()))
    columns.update(classify_dossier_text(text, cert_no))
    if not covers_whole and columns["certification_status"] == STATUS_IN_EFFECT:
        # No revocation in the pages read proves nothing about the pages not
        # read, so "in effect" would be a claim the read cannot support.
        columns["certification_status"] = STATUS_UNKNOWN
    if columns["certification_order_date"]:
        columns["pdf_fetch_status"] = FETCH_OK
    elif any(_is_certifying(str(section["title"])) for section in find_order_sections(text)):
        columns["pdf_fetch_status"] = FETCH_DATE_NOT_MATCHED
    else:
        columns["pdf_fetch_status"] = FETCH_NO_CERT_SECTION
    return columns


def read_dossiers(
    rows: list[dict[str, str]],
    *,
    fetch_pdf: Any = None,
    pdf_to_text: Any = None,
    delay_seconds: float = 0.25,
    timeout_seconds: int = DOSSIER_TIMEOUT_SECONDS,
    attempts: int = DOSSIER_ATTEMPTS,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, int]:
    """Fetch and classify each row's dossier PDF, in place.

    One retry per row on a transient failure; after a second failure the row
    keeps its empty columns, which reads as "not measured" rather than as a
    claim about the certification.
    """
    fetcher = fetch_pdf or fetch_document_bytes
    stats = {
        "rows": len(rows),
        "pdfs_fetched": 0,
        "image_only": 0,
        "revoked": 0,
        "in_effect": 0,
        "unknown": 0,
        "failures": 0,
    }

    for index, row in enumerate(rows, start=1):
        if index % 200 == 0:
            logger.info(
                "FL PERC dossier pass: %s/%s rows, %s fetched, %s failures",
                index,
                len(rows),
                stats["pdfs_fetched"],
                stats["failures"],
            )

        url = row.get("certification_pdf_url") or ""
        if not url:
            row["pdf_fetch_status"] = FETCH_NO_LINK
            stats["unknown"] += 1
            continue

        data: bytes | None = None
        try:
            data = _fetch_grid_html(
                fetcher,
                url,
                delay_seconds=delay_seconds,
                timeout_seconds=timeout_seconds,
                attempts=attempts,
                backoff_seconds=_DOSSIER_BACKOFF_SECONDS,
                sleep=sleep,
            )
        except Exception as exc:  # noqa: BLE001 - one bad PDF must not end the run
            logger.warning(
                "FL PERC dossier fetch failed after %s attempts for cert %s (%s): %s",
                attempts,
                row.get("certification_number", "?"),
                url,
                exc,
            )
            data = None

        if data is None:
            row["pdf_fetch_status"] = FETCH_FAILED
            stats["failures"] += 1
            stats["unknown"] += 1
            continue

        stats["pdfs_fetched"] += 1
        columns = dossier_columns(
            data, pdf_to_text=pdf_to_text, cert_no=str(row.get("certification_number") or "")
        )
        row.update(columns)

        if columns["is_image_only"] == "true":
            stats["image_only"] += 1
        status = columns["certification_status"]
        if status == STATUS_REVOKED:
            stats["revoked"] += 1
        elif status == STATUS_IN_EFFECT:
            stats["in_effect"] += 1
        else:
            stats["unknown"] += 1

    logger.info(
        "FL PERC dossier pass complete: %s rows, %s PDFs fetched, %s image-only, "
        "%s revoked, %s in effect, %s unknown, %s failures",
        stats["rows"],
        stats["pdfs_fetched"],
        stats["image_only"],
        stats["revoked"],
        stats["in_effect"],
        stats["unknown"],
        stats["failures"],
    )
    return stats


def fetch_grid_page(url: str, *, delay_seconds: float = 0.0, timeout: int = 120) -> str:
    """Fetch a certResults grid page with the full browser header set.

    perc.myflorida.com does not refuse the identifiable collector user agent,
    it never answers it: `CertNo=1501` timed out at 25s with the plain agent
    and returned in 0.7s with these headers (2026-09-29), and the bulk
    `Union=a` query spent three ten-minute timeouts the same way. That hang is
    what the flow's grid-step failures have been.
    """
    return fetch_bytes(
        url, delay_seconds=delay_seconds, timeout=timeout, headers=BROWSER_HEADERS
    ).decode("utf-8", errors="replace")


def scrape_certifications(
    *,
    delay_seconds: float = 0.25,
    fetch_html: Any = None,
    bulk_queries: tuple[tuple[str, str], ...] = BULK_QUERIES,
    gap_probe_ahead: int = GAP_PROBE_AHEAD,
    min_expected_rows: int = MIN_EXPECTED_ROWS,
    read_documents: bool = True,
    fetch_pdf: Any = None,
    pdf_to_text: Any = None,
    grid_timeout_seconds: int = GRID_TIMEOUT_SECONDS,
    grid_attempts: int = GRID_ATTEMPTS,
    sleep: Callable[[float], None] = time.sleep,
) -> list[dict[str, str]]:
    """Scrape FL PERC certifications via bulk substring GETs + CertNo gap fill.

    The bulk queries and CertNo probes go through ``_fetch_grid_html``, which
    retries transient failures (perc.myflorida.com renders slowly and
    sometimes stalls) with a long timeout and backoff. A bulk query failure
    after all attempts is fatal to the run — those pages are how the bulk of
    the certifications are found. A gap-fill or past-max probe failure is not:
    it is logged and the certification number is skipped so the run
    continues.
    """
    fetcher = fetch_html or fetch_grid_page
    scraped_at = datetime.now(UTC).replace(microsecond=0).isoformat()
    by_cert: dict[str, dict[str, str]] = {}
    skipped_cert_numbers: list[int] = []

    for field, value in bulk_queries:
        if field == "Union":
            url = _results_url(union=value, employer="")
        elif field == "Employer":
            url = _results_url(union="", employer=value)
        else:
            raise ValueError(f"Unknown bulk query field: {field}")
        html = _fetch_grid_html(
            fetcher,
            url,
            delay_seconds=delay_seconds,
            timeout_seconds=grid_timeout_seconds,
            attempts=grid_attempts,
            sleep=sleep,
        )
        _merge_rows(by_cert, parse_certification_table(html, scraped_at=scraped_at, source_page_url=url))

    if len(by_cert) < min_expected_rows:
        raise RuntimeError(
            f"FL PERC bulk queries returned only {len(by_cert)} certifications "
            f"(expected >= {min_expected_rows}); check host reachability for {SEARCH_URL}"
        )

    cert_ints = sorted(int(c) for c in by_cert)
    max_cert = cert_ints[-1]
    missing = [n for n in range(1, max_cert + 1) if str(n) not in by_cert]

    for cert_no in missing:
        url = _results_url(cert_no=cert_no)
        try:
            html = _fetch_grid_html(
                fetcher,
                url,
                delay_seconds=delay_seconds,
                timeout_seconds=grid_timeout_seconds,
                attempts=grid_attempts,
                sleep=sleep,
            )
        except Exception as exc:  # noqa: BLE001 - one bad cert must not end the run
            logger.warning(
                "FL PERC gap-fill probe failed for CertNo=%s after %s attempts: %s",
                cert_no,
                grid_attempts,
                exc,
            )
            skipped_cert_numbers.append(cert_no)
            continue
        _merge_rows(by_cert, parse_certification_table(html, scraped_at=scraped_at, source_page_url=url))

    # Probe past the current max for newly issued certification numbers.
    consecutive_empty = 0
    for cert_no in range(max_cert + 1, max_cert + gap_probe_ahead + 1):
        url = _results_url(cert_no=cert_no)
        try:
            html = _fetch_grid_html(
                fetcher,
                url,
                delay_seconds=delay_seconds,
                timeout_seconds=grid_timeout_seconds,
                attempts=grid_attempts,
                sleep=sleep,
            )
        except Exception as exc:  # noqa: BLE001 - one bad cert must not end the run
            logger.warning(
                "FL PERC past-max probe failed for CertNo=%s after %s attempts: %s",
                cert_no,
                grid_attempts,
                exc,
            )
            skipped_cert_numbers.append(cert_no)
            consecutive_empty += 1
            if consecutive_empty >= 10:
                break
            continue
        new_rows = parse_certification_table(html, scraped_at=scraped_at, source_page_url=url)
        if not new_rows:
            consecutive_empty += 1
            if consecutive_empty >= 10:
                break
            continue
        consecutive_empty = 0
        _merge_rows(by_cert, new_rows)

    if skipped_cert_numbers:
        logger.warning(
            "FL PERC scrape skipped %s certification number(s) after repeated fetch "
            "failures: %s",
            len(skipped_cert_numbers),
            skipped_cert_numbers,
        )
    scrape_certifications.skipped_cert_numbers = skipped_cert_numbers  # type: ignore[attr-defined]

    rows = list(by_cert.values())
    rows.sort(key=lambda row: int(row["certification_number"]))

    if read_documents:
        read_dossiers(
            rows,
            fetch_pdf=fetch_pdf,
            pdf_to_text=pdf_to_text,
            delay_seconds=delay_seconds,
            sleep=sleep,
        )
    return rows

def scrape_to_wide_csv(
    csv_path: Any,
    *,
    delay_seconds: float = 0.25,
    read_documents: bool = True,
    grid_timeout_seconds: int = GRID_TIMEOUT_SECONDS,
    grid_attempts: int = GRID_ATTEMPTS,
) -> int:
    rows = scrape_certifications(
        delay_seconds=delay_seconds,
        read_documents=read_documents,
        grid_timeout_seconds=grid_timeout_seconds,
        grid_attempts=grid_attempts,
    )
    return write_wide_csv(rows, csv_path, fieldnames=WIDE_FIELDNAMES)

