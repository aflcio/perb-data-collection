# Nevada EMRB employer directory

**Status:** `collector_shipped`  
**Collector:** `nv-emrb-employer-directory`
**Source:** Local Government Employer Data PDF  
**Grain:** One row per employer × union × unit.

## Collector

```bash
perb-collect nv-emrb-employer-directory --out ./out
```

Requires `pdftotext -layout`.

## Source notes

- 2027-01-01: the home page no longer links the PDF. The link is on
  [the directories page](https://www.emrb.nv.gov/directories/government-local-governments-and-labor-employee-organizations/),
  next to a similarly named employee-organization PDF that this collector does not read. The file
  itself (2025 Local Government Employer Data) had not moved and parses to 419 rows.
