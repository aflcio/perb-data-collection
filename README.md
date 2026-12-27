# PERB Data Collection

Open-source **research** and **collectors** for U.S. state and territorial
public-sector labor boards (PERBs and peers): certifications, bargaining-unit
rosters, election results, and decision indexes. It also covers the National
Mediation Board (airlines and railroads).

Maintained by the [AFL-CIO](https://aflcio.org). The data comes from the agencies'
own public pages; this project is not affiliated with or endorsed by any of them.

Collectors write **local wide CSV** (shared core columns plus agency-specific
extras). This project does **not** load warehouses, geocode addresses, or publish
harvested corpora.

## Install

Needs Python 3.12 or later.

```bash
git clone https://github.com/aflcio/perb-data-collection.git
cd perb-data-collection
pip install -e .

# Optional Playwright (needed for some bot-gated sites, e.g. KS PEERA fallback)
pip install -e '.[browser]'
playwright install chromium

# Dev / tests
pip install -e '.[dev]'
```

With [uv](https://docs.astral.sh/uv/), skip the installs: `uv run perb-collect --list` and
`make check` (lock check, then the tests) work from a fresh clone.

Some PDF-layout collectors also need [poppler](https://poppler.freedesktop.org/)
`pdftotext` on your `PATH`.

## Collect

```bash
perb-collect --list
perb-collect md-perb-election-certs --out ./out
```

That writes `out/md_perb_election_certs.csv`. The Maryland listing is one page, so it is a
quick first run; collectors that read a PDF per row take much longer.

Oneshot / harvest-file collectors (e.g. MN BMS, NH PELRB):

```bash
perb-collect mn-bms-certifications --out ./out --harvest path/to/harvest.jsonl
```

## Library API

```python
from pathlib import Path
from perb_data_collection.collectors.dc_perb_certifications import scrape_to_wide_csv

n = scrape_to_wide_csv(Path("out/dc_perb_certifications.csv"))
```

## Research

Agency profiles, reachability notes, and field maps live under
[`docs/research/`](docs/research/). Start with:

- [`docs/research/43-states-perb.md`](docs/research/43-states-perb.md) — agency profiles
- [`docs/research/registry.md`](docs/research/registry.md) — collector status per agency
- [`docs/research/playbook.md`](docs/research/playbook.md) — dual-probe research method
- [`docs/schema.md`](docs/schema.md) — shared wide-column contract

## Responsible use

- Prefer official public indexes and APIs.
- Use polite delays; do not hammer agency sites.
- Respect site terms of use and robots guidance.
- This project does **not** ship CAPTCHA-solving services.
- When a host is hard-blocked (WAF), document it and use oneshot/manual harvest
  rather than fragile scheduled scrapes.

Most requests identify this project in the User-Agent. Update the project URL in
`perb_data_collection.http.DEFAULT_USER_AGENT` when you fork.

Some do not. Several agencies' servers reject any client that does not look like a
browser, so these requests send a desktop Chrome User-Agent (`BROWSER_HEADERS` in the
same module): the Florida search pages, and the order and certification documents for
DC, Delaware, Florida, Iowa and Pennsylvania. The optional Kansas fallback drives a real
browser.

## Before you use the data

- The agency's document is the record. Follow `source_url` before relying on a row.
- An empty column means the source did not say, or the collector could not read it.
- Coverage differs by agency and year, so do not add states together as a national total.
  [`registry.md`](docs/research/registry.md) says what each collector covers.

## Contributing

See [`CONTRIBUTING.md`](CONTRIBUTING.md). New agencies should land a research
plan under `docs/research/agencies/` before a collector PR.

## License

MIT — see [`LICENSE`](LICENSE).
