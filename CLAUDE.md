# perb-data-collection

Collectors that read U.S. public-sector labor board sites and write wide CSV. This repo is
**public**: no internal hostnames, addresses, run IDs or credentials in code, docs, commits or
PR text. It does not load warehouses; a downstream pipeline installs it from git at a pinned ref.

## Commands

- `make check`: lock check and the full test suite (a few seconds). This is the merge gate; there
  is no hosted CI.
- `make hooks`: once per clone, runs `make check` before every push.
- `uv run pytest tests/test_<collector>.py -q`: one collector's tests.
- `uv run perb-collect --list`, `uv run perb-collect <slug> --out ./out`: run a collector live.
  `out/` is ignored; never commit collector output.

## Layout

- `src/perb_data_collection/collectors/<slug_with_underscores>.py`: one module per collector,
  registered in `collectors/__init__.py` (`COLLECTORS`).
- `http.py` (fetching), `csv_io.py` and `schema.py` (the wide CSV), `party_roles.py` and
  `captions.py` (employer and union from a caption), `pdf.py` (`pdftotext`, OCR).
- `tests/test_<collector>.py` with saved pages under `tests/fixtures/`.
- `docs/research/agencies/<slug>.md`: what is known about each source. `docs/research/registry.md`:
  status per agency. `docs/schema.md`: the shared columns.

## Rules

- **Tests never touch the network.** Collectors take an injectable fetcher (`fetch_html`,
  `fetch_json`); tests pass a fixture.
- **A count guard is a feature.** Where a source states its total, the collector raises when the
  parsed count differs. Fix the parser; do not loosen or remove the guard.
- **When a site's markup changes:** fetch the page once, save it as the fixture, fix the parser,
  keep a test that the previous markup still parses, and add the quirk with its date to the
  agency's research doc. Compare the rows parsed from the old and new fixtures before committing:
  a changed `row_key` orphans the row downstream and belongs in the PR's Merge Danger.
- **`row_key` is the downstream identity.** Keep it stable and within 128 characters.
- **Employer and union names come from the document or the caption's vocabulary**, never from
  which side of `v.` a party sits on. Leave a column empty when the source does not prove it.
- **Be polite to sources.** A handful of requests when investigating; no full scrape to test a
  parser change. Keep the identifiable user agent unless the agency doc records why a host needs
  `BROWSER_HEADERS`.
- **A block is a finding, not a bug.** A CAPTCHA, a bot challenge or a block on the caller's
  address is recorded in the agency doc and the registry status. Do not work around it (no
  challenge solving, no proxy rotation).
- **A fetch that works on one network proves nothing about another.** A 403 or challenge seen by
  a scheduled run is checked from that run's network before headers are changed.
- Standard library first (`dependencies = []`). Playwright only where the agency doc says it is
  required. Python 3.12, type hints, dataclasses.
- New agency: research doc and registry row first, then the collector (`CONTRIBUTING.md`).

## Pull requests

- Titles read `<AGENCY>: <what changed>` (see `git log`). PRs are squash-merged.
- The consumer pins a commit of this repo. After a merge, report the squash commit's SHA so the
  pin can be moved; a merge alone changes nothing downstream.
