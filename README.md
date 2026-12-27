# Global plant chemistry scanner

OpenAlex discovery → screening → open-access full text → model-assisted extraction with deterministic
provenance checks → PostgreSQL → one-way sync to a Google Sheet. Built to the "Revised Build Spec".

## What is verified and what is not

| Part | Status |
| --- | --- |
| Schema (2 migrations), upserts, checkpoint resume, crash recovery, reconciliation, DOI dedupe | Tested against a real PostgreSQL 16 (42 tests) |
| Quote-and-number provenance check, quarantine, unit/basis/plausibility rules | Tested with synthetic papers |
| Workbook import: 31 studies, 77 values → 29 staged unverified, 48 quarantined, 0 verified | Tested and dry-run |
| Query syntax | Checked in OpenAlex (turmeric chemical chunk 1 returns 6,756 works) |
| Live OpenAlex API, live model calls, real PDFs, real Google Sheet, Actions run | **Not run.** The build sandbox cannot reach those services. |
| Extraction accuracy on real papers | **Unmeasured.** This is the validation gate below. |

## Private inputs (not in this repo)

`data/workbook_export.txt` and `config/workbook_audit_*.json` hold the legacy workbook and its audit. They are
git-ignored on purpose; `import-workbook` and the 4 import tests need them locally and skip without them.

## Setup

1. Create a **new** Supabase project (not `moringa-prod`). Copy the **connection pooler** string (IPv4).
2. GitHub → Settings → Secrets and variables → Actions. Secrets: `OPENALEX_API_KEY`, `ANTHROPIC_API_KEY`,
   `DATABASE_URL`, `GOOGLE_SERVICE_ACCOUNT_JSON`, `SPREADSHEET_ID`. Variables (optional): `CONTACT_EMAIL`,
   `MAX_LLM_CALLS` (default 150), `PAGE_BUDGET`, `SCREEN_LIMIT`, `EXTRACT_LIMIT`.
3. Share the workbook with the service account (Editor).
4. Locally, with the same variables exported:

```
pip install -r requirements.txt
python main.py import-workbook --dry-run     # inspect data/import_dry_run/*.csv first
python main.py migrate
python main.py import-workbook               # legacy rows enter as unverified / quarantined
python main.py load-species
python main.py scan --species SP_CURCUMA_LONGA --pages 5 --screen 20 --extract 3
```

5. GitHub → Actions → **Plant Research Scan (manual)** → Run workflow. It never starts by itself. Watch it live in the
   run page or the `DB_Run_Log` and `DB_Run_Events` tabs. **Cancel workflow** stops it; finished papers are kept.

## Validation gate (set before the first real run)

| Test | Pass line |
| --- | --- |
| Count reconciliation: reported = retrieved + failed, every query | 100% |
| Sentinel recall: `python main.py audit --species ...` (`config/sentinels.json`) | at least 90% |
| Value accuracy: hand-check every value from 20 full-text papers against the source | at least 95% match, no unit/basis errors |
| Kill a run mid-batch, resume, re-run | zero duplicates or lost records |

Do not add species until this passes. Species status never becomes "Complete" automatically; the audit
leaves human-only checks (supplementary data, language limits, citation expansion) as `null`.

## Rules the code enforces

* A value is `Y` only if its verbatim quote is found in the retrieved text **and** the number is inside that
  quote **and** locator, basis, unit and plausibility checks pass. Ambiguous values stay `U` for review;
  failures go to `quarantine`.
* Original values are never overwritten; human verdicts (`Review_Verdicts` tab) set status only.
* The sheet sync writes only `DB_*` tabs. Legacy tabs are never touched.
* Fresh/dry/extract bases are never converted; `value_normalized` is a separate, empty-by-default column.
* A hard LLM-call budget (`MAX_LLM_CALLS`) stops the run cleanly and keeps checkpoints.

## Reliability notes (from the first live runs)

* Model API failures (key, credit, outage) stop the run cleanly: they are written to `execution_log` and the next run resumes.
* A failed quality rating is not stored as a finding. Up to 3 unrated studies are retried at the end of each run.
* `2,525` is stored as 2525 but always goes to review, because it may be a decimal comma.
* A verified value still does not prove that the number belongs to the named analyte. Human review covers that.

## Running from chat, without an API

`chat/paper-scan` is a Claude skill. Claude reads the papers in the chat; `scan.py` applies the same quote checks as the
pipeline and prints checksummed SQL. No API key, GitHub Action or schedule. Build it with
`python chat/build_skill.py paper-scan.skill`. Put `SUPABASE_PROJECT` and `SHEET_ID` in `chat/ids.local.json` first
(git-ignored).

## Run tracking

* `execution_log`: one row per run from the moment it starts. Status is `running`, `completed`, `completed_with_errors`,
  `stopped_early` (budget or model outage), `cancelled`, `failed`, or `died` (killed without a chance to report).
* `run_events`: a timestamped line per stage, per paper, and per error, with the paper ID.
* One paper that breaks the code is logged and parked for 7 days; the run continues.
* Sheet times end in `_pt` (Pacific). Rows saved before migration 004 have a blank `created_at_pt`.

## Known gaps

* Citation-network expansion (referenced/citing works) is not automated; the audit reports it as `null`.
* Scanned PDFs without a text layer are logged as failed full text (no OCR).
* Tables that PDF text extraction flattens badly may produce review items rather than verified values.
* Supplementary datasets are not fetched.


## Read-only publication release audit

Run `python main.py validate --species SP_CURCUMA_LONGA` after migration. Exit code
`2` means publication release remains blocked; `0` is reserved for a future
completed, independently documented release certificate. The command never
modifies data.

`src/release_gate.py` adds two distinct gates:

1. **Measurement gate:** a source quote and numerical check alone do not
   establish analytical reliability. A release-eligible record needs independent
   human verification, a source locator and quote, original numerical value,
   recognized basis/unit, method, complete 15-domain quality assessment, and
   no unresolved core quality concern.
2. **Corpus/pilot gate:** every search snapshot must reconcile, at least 20
   full-text papers must be manually reviewed, at least 95% of hand-checked
   measurements must match the originals, there must be zero unit/basis
   errors and unresolved duplicate groups, and the coverage limitations must
   have explicit sign-off. The helper accepts measured counts, not guesses.

**Current status:** the live database and full-text pilot have not been
independently executed or certified by this GitHub update. `validate` will
therefore report `publication_ready: false`, even if some individual
measurements are eligible. GitHub CI tests deterministic synthetic cases;
it cannot independently verify the underlying papers.

### Existing historical turmeric backlog

The prior research workbook contains incomplete OpenAlex discovery paging
(including pages 1–2 missing from the search-hit ledger for the primary
turmeric query) and four suspected duplicate-report pairs. These are
**open review tasks**, not excluded studies or confirmed duplicates.
Do not mark them resolved without fetching the source, matching versions,
checking independent experimental units, and recording a reviewer/verdict.

Do **not** import legacy sheets straight into a production 'verified' table.
Use `import-workbook --dry-run`, then curate the quarantined records and
run the pilot. Leave originals and all user-edited tabs untouched.

### Explicit reviewer checklist

- Resolve DOI/PMID/PMCID and verify study title, year, type, and corrections.
- Verify original species/taxon, part, preparation and independent samples.
- Record each solvent mixture/concentration, extraction temperature/time,
  and sequential fraction as its own experimental unit.
- Match *every* reported value to its page/table and source quote; preserve
  uncertainty, sample basis and original unit. Verify conversion by hand.
- Record whether standards, calibration, reference material, blanks,
  recovery, detection/quantification limits, biological/technical replicates,
  and statistical design were actually reported; missing is **unknown**,
  never zero or successful.
- Confirm potential duplicate reports and preprint/publisher versions without
  discarding distinct experiments.
- Reconcile every cursor/page, archived query/filter and count before
  claiming completion within a stated source/date scope.
- Require explicit human authorization for a research-ready release; never
  equate in-vitro assay activity with therapeutic efficacy.
