"""Nebraska CIR Reporter decision index.

WHAT THIS FILE IS FOR
---------------------
Enumerate CIR Reporter volumes on nebraska.gov's reporter_and_appeals_search,
parse decision filenames for citation / year / party hints, enrich parties from
decision HTML captions when fetchable (infra-75), and land a wide index feed
through shared state-PERB ACE (GeoCensus).

Most CIR matters are wage/interest disputes rather than pure certifications;
`canonical_case_type` defaults to ARBITRATION with filename heuristics for
representation-ish language. Cadence is monthly (volume archive).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from html import unescape
from typing import Any
from urllib.parse import unquote, urljoin

from perb_data_collection.csv_io import write_wide_csv
from perb_data_collection.dates import find_dates
from perb_data_collection.http import fetch_url
from perb_data_collection.party_roles import (
    assign_roles,
    clean_party_text,
    is_personal_name,
    strip_unbalanced_parens,
)

FLOW_NAME = "NE CIR Reporter Flow"
REPORT_PREFIX = "ne_cir_reporter"
AGENCY_CODE = "NE_CIR"
BASE_URL = "https://www.nebraska.gov"
INDEX_URL = (
    f"{BASE_URL}/ncir/reporter_and_appeals_search/index.cgi?type=reporter"
)

WIDE_FIELDNAMES: tuple[str, ...] = (
    "row_key",
    "source_agency_code",
    "case_number",
    "canonical_case_type",
    "native_case_type",
    "cir_volume",
    "cir_page",
    "decision_year",
    "decision_date",
    "decision_date_raw",
    "decision_date_precision",
    "cir_case_number",
    "employer_name",
    "union_name",
    "petitioner",
    "respondent",
    "party_source",
    "document_title",
    "jurisdiction_city",
    "jurisdiction_state",
    "employer_street",
    "employer_zip",
    "source_page_url",
    "source_url",
    "scraped_at",
)

_VOLUME_RE = re.compile(
    r"index\.cgi\?dir=(\d+_CIR_xx)&type=reporter",
    flags=re.I,
)
_DECISION_HREF_RE = re.compile(
    r'href="([^"]*data/reporter/[^"]+\.html?)"',
    flags=re.I,
)
# 19_CIR_13_(2014)_NAPE_Local_61_NE_Dept._Corrections.htm
# 1_CIR_1_(1948).html
_FILENAME_RE = re.compile(
    r"^(?P<vol>\d+)_CIR_?(?P<page>\d+)__?\((?P<year>\d{4})\)(?:_(?P<rest>.+))?$",
    flags=re.I,
)
# Only page numbers and their separators may come between CIR and its year.
# A later parenthesized year may belong to a Nebraska Supreme Court citation.
_CIR_CITATION_RE = re.compile(
    r"^\d+\s+CIR\s*(?P<page>\d+)(?:-\d+)?(?:\s*,\s*\d+(?:-\d+)?)*"
    r"(?:\s*\((?:from\s+\d{4}\s+to\s+)?(?P<year>\d{4})\))?",
    flags=re.I,
)
_COURT_HEADING_RE = re.compile(
    r"\b(?:in\s+the\s+)?court\s+of\s+industrial\s+relations"
    r"(?:\s+of\s+the\s+state\s+of\s+nebraska)?\b"
    r"|\b(?:nebraska\s+)?commission\s+of\s+industrial\s+relations\b",
    flags=re.I,
)
_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"[ \t]+")
#: Filename / index tokens that are the respondent employer, not a union (infra-75).
_EMPLOYER_ONLY_UNION = re.compile(
    r"^(STATE OF NE(?:BRASKA)?|THE STATE OF NE(?:BRASKA)?)\b",
    re.I,
)
_EMPLOYER_CUES = re.compile(
    r"\b(city of|county of|state of|department|school district|village of|"
    r"public schools|board of education)\b",
    re.I,
)
_UNION_CUES = re.compile(
    r"\b(association|local\s+\d|afscme|iaff|fop|brotherhood|federation|"
    r"union|nape|teamsters|nebrask?a education)\b",
    re.I,
)


def _absolute_url(href: str) -> str:
    return urljoin(BASE_URL + "/", href)


def list_volume_dirs(html: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for vol in _VOLUME_RE.findall(html):
        key = vol.upper()
        if key in seen:
            continue
        seen.add(key)
        found.append(vol)
    # Stable numeric order.
    found.sort(key=lambda v: int(v.split("_", 1)[0]))
    return found


def volume_index_url(volume_dir: str) -> str:
    return (
        f"{BASE_URL}/ncir/reporter_and_appeals_search/index.cgi"
        f"?dir={volume_dir}&type=reporter"
    )


def list_decision_hrefs(html: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for href in _DECISION_HREF_RE.findall(html):
        key = href.lower()
        if key in seen:
            continue
        seen.add(key)
        found.append(href)
    found.sort(key=str.lower)
    return found


def _split_parties(rest: str) -> tuple[str, str]:
    """Heuristic: last '_v_' / '_City_of_' chunk tends to be employer side."""
    text = rest.replace("__", "_")
    text = re.sub(r"_+", " ", text).strip()
    text = text.replace(" Ass n", " Ass'n").replace(" Int l", " Int'l")
    lowered = text.lower()
    for sep in (" v ", " vs "):
        if sep in lowered:
            idx = lowered.rfind(sep)
            left = text[:idx].strip(" -_")
            right = text[idx + len(sep) :].strip(" -_")
            return right, left  # employer, union guess
    city = re.search(
        r"(.+?)\s+(City of .+)$",
        text,
        flags=re.I,
    )
    if city:
        return city.group(2).strip(), city.group(1).strip()
    # A filename can name only the employer.
    return text, ""


def _canonical_from_title(title: str) -> str:
    lowered = title.lower()
    if "decertif" in lowered:
        return "DECERTIFICATION"
    if any(k in lowered for k in ("certif", "represent", "election", "bargaining unit")):
        return "CERTIFICATION"
    return "ARBITRATION"


# Word's "Save as Web Page" wraps the document in metadata: an <o:DocumentProperties>
# block (author, word counts, "15.00"), <w:WordDocument> settings ("false false
# false EN-US X-NONE X-NONE") and latent styles, all inside conditional
# comments. Stripped only of tags, that metadata ran into the first caption
# line, and 19 CIR 191's union read "99 28 14032 15.00 false false false EN-US
# ... IBEW LOCAL 1536".
_WORD_METADATA_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?is)<head\b.*?</head>"),
    re.compile(r"(?is)<!--\[if[^\]]*\]>.*?<!\[endif\]-->"),
    re.compile(r"(?is)<xml\b.*?</xml>"),
    re.compile(r"(?is)<(script|style)\b.*?</\1>"),
    re.compile(r"(?is)<!--.*?-->"),
)


def _html_to_lines(html: str) -> list[str]:
    for pattern in _WORD_METADATA_RES:
        html = pattern.sub(" ", html)
    # Word wraps its source at ~80 columns mid-paragraph ("Case\n  No. 1427"),
    # so source newlines are spaces; only block tags end a line.
    html = re.sub(r"[\r\n]+", " ", html)
    html = re.sub(r"(?i)<(br|/p|/div|/tr|/li|/h[1-6]|/td)\b[^>]*>", "\n", html)
    text = _TAG.sub(" ", html)
    text = unescape(text).replace("\xa0", " ")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for raw in text.split("\n"):
        line = _WS.sub(" ", raw).strip(" \t,;")
        if line:
            lines.append(line)
    return lines


_CASE_NO_RE = re.compile(r"\bcase\s+no\.?\s*(?P<num>\d+(?:\.\d+)?)", flags=re.I)
_LEGACY_CASE_NOS_RE = re.compile(
    r"\bcases?\s+nos?\.?\s*[:#]?\s*\d+(?:[.-]\d+)?"
    r"(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+)\d+(?:[.-]\d+)?)*",
    flags=re.I,
)
_LEGACY_ROLE_RE = re.compile(r"\b(plaintiff|defendant)s?\b[.,;:) \t]*$", re.I | re.M)
_LEGACY_JOIN_RE = re.compile(r"^(?:vs?\.?\s+|and\s+)", re.I)
_UNINCORPORATED_RE = re.compile(r",\s+an unincorporated association$", re.I)


def _legacy_caption(caption: str) -> tuple[str, str] | None:
    caption = _CIR_CITATION_RE.sub("", caption).lstrip(" .,:;")
    caption = _COURT_HEADING_RE.sub("", caption, count=1)
    caption = _LEGACY_CASE_NOS_RE.sub(" ", caption)
    sides: dict[str, str] = {}
    start = 0
    for label in _LEGACY_ROLE_RE.finditer(caption):
        side = " ".join(strip_unbalanced_parens(caption[start : label.start()]).split())
        side = _LEGACY_JOIN_RE.sub("", side.strip(" ,;:."))
        # Semicolons can list multiple parties under one plural label.
        first = side.split(";", 1)[0].strip(" ,;:.")
        sides.setdefault(label.group(1).lower(), _UNINCORPORATED_RE.sub("", first))
        if "plaintiff" in sides and "defendant" in sides:
            return sides["plaintiff"], sides["defendant"]
        start = label.end()
    return None


def parse_decision_caption(html: str) -> tuple[str, str] | None:
    """Return (employer_name, union_name) from a CIR decision body caption.

    Word-exported decisions put Petitioner / v. / Respondent in the body. Prefer
    that over filename abbreviations (infra-75). Roles are decided by content
    (:func:`perb_data_collection.party_roles.assign_roles`), not by which side
    of the "v." a party sits on: employers petition the CIR too.
    """
    parsed = parse_decision_document(html)
    if not parsed["petitioner"] or not parsed["respondent"]:
        return None
    if not parsed["employer_name"] and not parsed["union_name"]:
        return None
    return parsed["employer_name"], parsed["union_name"]


def parse_decision_document(html: str) -> dict[str, str]:
    """Caption sides, roles by content, the CIR case number and the filed date."""
    out = {
        "petitioner": "",
        "respondent": "",
        "employer_name": "",
        "union_name": "",
        "cir_case_number": "",
        "decision_date": "",
        "decision_date_raw": "",
        "decision_date_precision": "",
    }
    lines = _html_to_lines(html)
    if not lines:
        return out

    start = 0
    for i, line in enumerate(lines):
        if "commission of industrial relations" in line.lower():
            start = i + 1
            break

    end = body_start = len(lines)
    for i in range(start, len(lines)):
        low = lines[i].lower()
        if "findings and order" in low or low.startswith(("nature of the case", "filed ")):
            body_start = i
            break
        if end == len(lines) and low.startswith("case no"):
            end = i
    end = min(end, body_start)

    legacy = _legacy_caption("\n".join(lines[:body_start]))
    case_no = _CASE_NO_RE.search("\n".join(lines[start:]))
    if case_no:
        out["cir_case_number"] = case_no.group("num")
    # The decision's own "Filed March 6, 2017" line under the caption; later
    # "filed" verbs in the body ("the Petitioner filed ...") carry other dates.
    filed = None
    date_start = body_start if legacy else end
    for line in lines[date_start : date_start + 12]:
        if re.match(r"(?i)^filed\b", line):
            hits = find_dates(line)
            filed = hits[0] if hits else None
            break
    if filed:
        out["decision_date"] = filed.iso
        out["decision_date_raw"] = filed.raw
        out["decision_date_precision"] = filed.precision

    if legacy:
        left, right = legacy
    else:
        caption = " ".join(lines[start:end])
        # Split on a standalone v. / vs. between parties.
        split = re.split(r"(?<![A-Za-z])vs?\.?(?![A-Za-z])", caption, maxsplit=1, flags=re.I)
        if len(split) != 2:
            return out
        left, right = map(clean_party_text, split)

    if not left or not right:
        return out
    out["petitioner"], out["respondent"] = left[:240], right[:240]
    employer, union = assign_roles(left, right)
    if _COURT_HEADING_RE.search(employer) or _CIR_CITATION_RE.match(employer):
        employer = ""
    out["employer_name"], out["union_name"] = employer[:240], union[:240]
    return out


def _scrub_employer_as_union(employer: str, union: str) -> tuple[str, str]:
    """Move known employer-only tokens out of union_name (infra-75)."""
    if union and _EMPLOYER_ONLY_UNION.match(union.strip()):
        if not employer or _EMPLOYER_ONLY_UNION.match(employer.strip()):
            return union.strip(), ""
        return employer, ""
    return employer, union


def parse_decision_filename(
    href: str,
    *,
    volume_dir: str,
    volume_page_url: str,
    scraped_at: str,
) -> dict[str, str] | None:
    name = unquote(href.rsplit("/", 1)[-1])
    stem = re.sub(r"\.html?$", "", name, flags=re.I)
    match = _FILENAME_RE.match(stem)
    if not match:
        # Still land a row with raw filename.
        case_number = stem.replace("_", " ")
        citation = _CIR_CITATION_RE.match(case_number)
        year = (citation.group("year") or "") if citation else ""
        return {
            "row_key": f"{AGENCY_CODE}:{stem[:120]}",
            "source_agency_code": AGENCY_CODE,
            "case_number": case_number[:80],
            "canonical_case_type": "ARBITRATION",
            "native_case_type": "CIR_REPORTER",
            "cir_volume": volume_dir.split("_", 1)[0],
            "cir_page": citation.group("page") if citation else "",
            "decision_year": year,
            "decision_date": "",
            "decision_date_raw": "",
            "decision_date_precision": "year" if year else "",
            "cir_case_number": "",
            "employer_name": "",
            "union_name": "",
            "petitioner": "",
            "respondent": "",
            "party_source": "",
            "document_title": stem,
            "jurisdiction_city": "",
            "jurisdiction_state": "NE",
            "employer_street": "",
            "employer_zip": "",
            "source_page_url": volume_page_url,
            "source_url": _absolute_url(href),
            "scraped_at": scraped_at,
        }

    vol = match.group("vol")
    page = match.group("page")
    year = match.group("year")
    rest = match.group("rest") or ""
    employer, union = _split_parties(rest) if rest else ("", "")
    if employer and union:
        # "City of Plattsmouth v Int Union Op Eng 571": the side after "v" is
        # not always the employer. Swap when the content proves either side
        # sits in the other's place; otherwise keep the positional guess.
        proved_employer, proved_union = assign_roles(union, employer)
        if proved_employer == union or proved_union == employer:
            employer, union = union, employer
            if is_personal_name(re.sub(r"\s+et\s+al\.?$", "", employer, flags=re.I)):
                employer = ""
    employer, union = _scrub_employer_as_union(employer, union)
    if _COURT_HEADING_RE.search(employer) or _CIR_CITATION_RE.match(employer):
        employer = ""
    case_number = f"{vol} CIR {page} ({year})"
    title = unquote(stem)
    return {
        "row_key": f"{AGENCY_CODE}:{vol}_CIR_{page}_{year}",
        "source_agency_code": AGENCY_CODE,
        "case_number": case_number,
        "canonical_case_type": _canonical_from_title(title),
        "native_case_type": "CIR_REPORTER",
        "cir_volume": vol,
        "cir_page": page,
        "decision_year": year,
        "decision_date": "",
        "decision_date_raw": "",
        "decision_date_precision": "year",
        "cir_case_number": "",
        "employer_name": employer,
        "union_name": union,
        "petitioner": "",
        "respondent": "",
        "party_source": "filename" if (employer or union) else "",
        "document_title": title,
        "jurisdiction_city": "",
        "jurisdiction_state": "NE",
        "employer_street": "",
        "employer_zip": "",
        "source_page_url": volume_page_url,
        "source_url": _absolute_url(href),
        "scraped_at": scraped_at,
    }


def enrich_row_from_decision_html(row: dict[str, str], html: str) -> dict[str, str]:
    """Prefer caption parties, the CIR case number and the filed date."""
    parsed = parse_decision_document(html)
    out = dict(row)
    for key in (
        "petitioner", "respondent", "cir_case_number", "decision_date",
        "decision_date_raw", "decision_date_precision",
    ):
        if parsed[key]:
            out[key] = parsed[key]
    if parsed["decision_date"]:
        out["decision_year"] = parsed["decision_date"][:4]
    if not (parsed["employer_name"] or parsed["union_name"]):
        return out
    employer, union = _scrub_employer_as_union(parsed["employer_name"], parsed["union_name"])
    out["party_source"] = "caption"
    # The caption decides both columns; a filename guess never survives beside it.
    out["employer_name"] = employer
    out["union_name"] = union
    return out


def scrape_reporter(
    *,
    delay_seconds: float = 0.25,
    fetch_html: Any = None,
    fetch_decision_bodies: bool = True,
) -> list[dict[str, str]]:
    fetcher = fetch_html or fetch_url
    scraped_at = datetime.now(UTC).replace(microsecond=0).isoformat()
    index_html = fetcher(INDEX_URL, delay_seconds=delay_seconds)
    volumes = list_volume_dirs(index_html)
    if not volumes:
        raise RuntimeError(f"NE CIR reporter index found 0 volumes: {INDEX_URL}")

    rows: list[dict[str, str]] = []
    seen_keys: set[str] = set()
    for volume_dir in volumes:
        page_url = volume_index_url(volume_dir)
        vol_html = fetcher(page_url, delay_seconds=delay_seconds)
        for href in list_decision_hrefs(vol_html):
            parsed = parse_decision_filename(
                href,
                volume_dir=volume_dir,
                volume_page_url=page_url,
                scraped_at=scraped_at,
            )
            if parsed is None:
                continue
            if parsed["row_key"] in seen_keys:
                continue
            seen_keys.add(parsed["row_key"])
            if fetch_decision_bodies:
                try:
                    decision_html = fetcher(
                        parsed["source_url"], delay_seconds=delay_seconds
                    )
                    parsed = enrich_row_from_decision_html(parsed, decision_html)
                except Exception:
                    # Filename parties remain; a single bad decision must not
                    # abort the volume harvest.
                    pass
            rows.append(parsed)

    if not rows:
        raise RuntimeError("NE CIR reporter volumes parsed 0 decisions")
    rows.sort(key=lambda row: (row["cir_volume"].zfill(3), row["cir_page"].zfill(5)))
    return rows


def scrape_to_wide_csv(
    csv_path: Any,
    *,
    delay_seconds: float = 0.25,
    fetch_decision_bodies: bool = True,
) -> int:
    rows = scrape_reporter(
        delay_seconds=delay_seconds,
        fetch_decision_bodies=fetch_decision_bodies,
    )
    return write_wide_csv(rows, csv_path, fieldnames=WIDE_FIELDNAMES)
