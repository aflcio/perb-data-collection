# Contributing

Bug reports, fixes and new agencies are welcome. For a bug or a new source,
[open an issue](https://github.com/aflcio/perb-data-collection/issues) first so nobody
does the work twice.

## Set up

You need [uv](https://docs.astral.sh/uv/) and, for some PDF collectors,
[poppler](https://poppler.freedesktop.org/) (`pdftotext`).

1. Fork the repo on GitHub and clone your fork.
2. Run `make check`. It should pass before you change anything.
3. Run `make hooks` once, so `make check` runs before every push.
4. Create a branch, such as `wa-perc-status-column`.

## Fix a collector

1. Open the agency's page and see what changed.
2. Save the page, or the part that matters, under `tests/fixtures/`.
3. Add a test that fails on it, then fix the parser. Keep the older fixture passing.
4. Note what changed, with the date, in `docs/research/agencies/<slug>.md`.

`row_key` identifies a row for everyone using the data. Do not change how it is built
unless the pull request says so and why.

## Add an agency

Research comes first:

1. Follow [`docs/research/playbook.md`](docs/research/playbook.md) and write
   `docs/research/agencies/<slug>.md`.
2. Add the agency's status and the date you checked it to
   [`docs/research/registry.md`](docs/research/registry.md).

Then the collector. Start from this in
`src/perb_data_collection/collectors/xx_perb_certifications.py`:

```python
"""Example State PERB certification list."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urljoin

from perb_data_collection.csv_io import write_wide_csv
from perb_data_collection.http import fetch_url, strip_html_text

AGENCY_CODE = "XX_PERB"
LISTING_URL = "https://perb.example.gov/certifications"

WIDE_FIELDNAMES: tuple[str, ...] = (
    "row_key",
    "source_agency_code",
    "case_number",
    "canonical_case_type",
    "employer_name",
    "union_name",
    "jurisdiction_state",
    "source_page_url",
    "source_url",
    "scraped_at",
)


def parse_listing(html: str, *, scraped_at: str) -> list[dict[str, str]]:
    """One row per certification: case number (linked), employer, union."""
    rows: list[dict[str, str]] = []
    for row_html in re.findall(r"<tr[^>]*>(.*?)</tr>", html, flags=re.I | re.S):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row_html, flags=re.I | re.S)
        if len(cells) < 3:
            continue
        case_number = strip_html_text(cells[0])
        link = re.search(r'href="([^"]+)"', cells[0], flags=re.I)
        rows.append(
            {
                "row_key": f"{AGENCY_CODE}:{case_number}",
                "source_agency_code": AGENCY_CODE,
                "case_number": case_number,
                "canonical_case_type": "CERTIFICATION",
                "employer_name": strip_html_text(cells[1]),
                "union_name": strip_html_text(cells[2]),
                "jurisdiction_state": "XX",
                "source_page_url": LISTING_URL,
                "source_url": urljoin(LISTING_URL, link.group(1)) if link else LISTING_URL,
                "scraped_at": scraped_at,
            }
        )
    return rows


def scrape_to_wide_csv(csv_path: Any, *, delay_seconds: float = 0.3, fetch_html: Any = None) -> int:
    fetcher = fetch_html or fetch_url
    scraped_at = datetime.now(UTC).replace(microsecond=0).isoformat()
    rows = parse_listing(fetcher(LISTING_URL, delay_seconds=delay_seconds), scraped_at=scraped_at)
    if not rows:
        raise RuntimeError(f"Parsed 0 rows: {LISTING_URL}")
    return write_wide_csv(rows, csv_path, fieldnames=WIDE_FIELDNAMES)
```

Then:

1. Register it in `COLLECTORS` in `collectors/__init__.py`.
2. Save a small sample page in `tests/fixtures/` and test the parser against it, in
   `tests/test_<collector>.py`.
3. Run it once for real: `uv run perb-collect <slug> --out ./out`. Compare a few rows and the
   row count with the agency's page. `out/` is ignored; do not commit collected data.

What we look for:

- The columns in [`docs/schema.md`](docs/schema.md), where the source has them. Extra
  agency columns are fine.
- Zero rows is an error, never an empty file. If the page states a total, check against it.
- An empty column when the source does not say. Do not guess an employer or a union.
- Python's standard library. Playwright only when the research doc shows plain requests fail.
- Tests that never touch the network.
- Polite requests: a delay between them, and no CAPTCHA solving or proxy rotation.

## Send it

`make check` runs the lock check and the tests. There is no hosted CI, so say in the pull
request that it passed. Title it `<AGENCY>: <what changed>` and say how you compared the
output with the agency's page. Pull requests are squash-merged.

Python 3.12 or later, type hints, dataclasses over TypedDict. Loading the data into a
database, geocoding it or matching it to other sources belongs in your own project.

By contributing you agree that your work is released under the [MIT license](LICENSE).
