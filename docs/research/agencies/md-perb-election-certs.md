# Maryland PERB election certifications

**Status:** `collector_shipped`  
**Collector:** `md-perb-election-certs`
**Source:** https://laborboard.maryland.gov/ (election certifications listing)  
**Grain:** One row per unique published board document (35 unique documents from 37 listing entries, 2026-12-01).

## Collector

```bash
perb-collect md-perb-election-certs --out ./out
```

The collector asserts the page’s displayed total matches the parsed row count.

## Source quirks

- The listing titles are not structured party data. They inconsistently combine case numbers,
  unions, employers, bargaining units, and intervenors, so generic comma or dash splitting is not
  safe. Employer and union fields are normalized per document from the linked board PDFs.
- `/media/<id>` links are direct PDFs even though the URLs do not end in `.pdf`.
- The board replaces a document under a new media ID, which changes its row key. PERB EL 2026-01
  (February 5, 2026) was first media `500`, a saved Acrobat browser-viewer page served as
  `application/pdf`; by 2026-12-01 the listing linked media `502`, the certification itself, and
  `500` was no longer listed.
- Listing `<article>` elements carry an open attribute and class list. By 2026-09-30 the board had
  added an empty modifier class (`maryland-listing-item__`), and by 2026-12-01 a
  `data-component-id` attribute ahead of `class`; each read as zero articles to a fixed match.
- Media IDs `260` and `412` are the same PDF, as are `310` and `425`. The collector retains the
  lower media ID in each pair and omits the duplicate listing entry.
- Three older documents do not publish a case number in the listing title. Those values remain
  blank instead of being inferred.
- Some PDFs are image-only. The collector does not OCR them at ingestion time; the verified party
  normalization is explicit, while PDF reading and citation remain CLRR curation concerns.
