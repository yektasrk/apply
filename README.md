# Apply

Apply is a private job-search automation workspace covering the full flow from
job discovery to application: scheduled scraping appends deduped LinkedIn rows to
a shared Google Sheet and sends a Telegram summary, an agent skill triages the
rows, and the application skill fills forms — writing a tailored cover letter on
demand — while pausing before the final submit for user review.

The tracked Python app lives in `job_finder/`. Personal material — CVs,
`resume.md`, `raw/`, `wiki/`, `cover_letters/`, `.env`, and
`service_account.json` — is intentionally Git-ignored.

## Repository Contents

```text
apply/
├── job_finder/            # Scraping, career pages, dedupe, sheet writes, availability, cleanup
├── skills/                # Canonical tool-neutral agent skills (source of truth)
├── .codex/skills/         # Codex discovery mirror (symlinks into skills/)
├── .claude/skills/        # Claude discovery mirror (symlinks into skills/)
├── .github/workflows/     # Scheduled and manual scrape runs
├── tests/                 # Scraper and availability-check tests
├── AGENTS.md              # Shared workspace rules for agent/wiki work
├── CLAUDE.md              # Claude-specific notes (imports AGENTS.md)
├── setup-agent-skills.sh  # Rebuilds both per-tool skill mirrors
└── serve_wiki.py          # Local wiki preview server
```

## Setup

Use Python 3.13 to match GitHub Actions.

```bash
python3 -m venv .venv && source .venv/bin/activate && python -m pip install -r requirements.txt
```

Copy `.env.example` to `.env` and fill it in; every runtime setting is documented
there. `SEARCH_TERMS` and `PROXIES` are comma-separated lists. JobSpy 1.5.0
ignores `JOB_TYPE` and `REMOTE_ONLY` for LinkedIn. Countries and their sheet
tabs are defined in `job_finder/config.py`.

### LinkedIn discovery

JobSpy 1.5.0 parses listing cards and details. The adapter in
`job_finder/linkedin_client.py` controls pagination so it can stop on the first
429 and read Retry-After. Run the parser tests before upgrading JobSpy.

- Each country uses one Boolean OR query by default. Set
  `LINKEDIN_COMBINE_TERMS=false` for separate queries with independent timestamps.
  Each query stops at `LINKEDIN_MAX_PAGES` (2 by default) or `RESULTS_WANTED`,
  whichever comes first. Combined ranking and page limits can miss postings.
- The first search looks back `HOURS_OLD` (36 hours). Later searches cover time
  since the last successful search plus 15 minutes, rounded up to whole hours
  and capped at that same maximum. Partial results are kept. Failed or partial
  searches do not advance their timestamps. A sheet write must succeed first.
- Discovery deduplicates by posting ID against both live and archived URLs,
  writes new cards, and sends Telegram alerts before opening job pages.
- Live LinkedIn rows with blank descriptions serve as the retry queue, including
  existing rows. Untriaged jobs must match the core roles in `fit.py`. Suitable
  jobs also qualify. Title exclusions, application evidence and closed, applied
  or rejected rows are skipped. The worker rechecks URLs and fills only empty
  detail fields. A failed lookup stays queued without a second alert.
- `FETCH_DESCRIPTION=false` disables enrichment. Otherwise up to
  `LINKEDIN_DETAILS_PER_RUN` (4) requests are shared between the two countries.
  The daily allowance starts at 40 attempts across both countries. After
  throttling it halves at the next UTC day boundary (minimum 10). A day with
  detail attempts and no throttling restores 10, up to 40.
- A 429, 403 or 999 during discovery or enrichment pauses both countries for
  at least one hour, honoring longer Retry-After values. The workflow summary
  reports search outcomes, detail counts and pauses. A hidden tab named
  `_linkedin_state` in the live spreadsheet holds checkpoints, the daily
  allowance, queue cursors and cooldown. Keep it intact. Avoid concurrent local
  runs against the same sheet. Manual single-URL imports are independent.

### Google Sheets

1. Enable the Google Sheets API and Google Drive API in a Google Cloud project.
2. Create a service account, download its JSON key, and save it locally as
   `service_account.json`.
3. Create a second, empty spreadsheet to serve as the archive.
4. Share **both** sheets with the service account email as an editor. A
   share-link is not enough; a service account has no browser session and must
   be added by address.
5. Set `GOOGLE_SHEET_ID` and `GOOGLE_ARCHIVE_SHEET_ID` in `.env` from the sheet
   URLs. Both are required — see [Two Spreadsheets](#two-spreadsheets).

Country tabs are created on demand in both spreadsheets.

### Telegram

Create a bot with `@BotFather`, add it to the target channel as an
administrator, and set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHANNEL_ID`. For a
public channel the ID can be `@channel_name`; for a private one, use the numeric
ID.

## Run Locally

```bash
python -m job_finder.main --country germany
python -m job_finder.add_job --country denmark https://www.linkedin.com/jobs/view/1234567890
python -m job_finder.check_availability --dry-run
python -m job_finder.check_availability --country denmark
```

The availability checker scans configured country tabs by default; `--tab`,
`--gid`, or a full sheet URL with `gid=...` narrows it to one tab. It only marks
a row `Closed` on a recognized closed-posting signal, and flushes pending writes
every `--write-batch-size` rows (default 100).

**Only rows marked `Suitable` or `⭐ Ultra Suitable` are checked**, because `job_status` has no separate
availability field — writing `Closed` overwrites whatever verdict was there, and
those are the only ones worth replacing that way. A row is also skipped when
its status is `Applied` or when `application_result` or `applied_at` is nonblank,
so a real outcome is never buried under an availability result. Both protections
hold under `--force`, which otherwise widens the scan to every row.

Tests need the optional runner:

```bash
python -m pip install pytest && python -m pytest tests -q
```

## Two Spreadsheets

Job rows live in two Google Sheets, each with the same country tabs:

| Sheet | Env var | Holds |
| --- | --- | --- |
| Live | `GOOGLE_SHEET_ID` | untriaged rows, `Suitable` rows, and applications in flight |
| Archive | `GOOGLE_ARCHIVE_SHEET_ID` | `Not Suitable` rows, with every column including `description` |

The live sheet is the working set, kept small enough to actually work in; the
archive keeps the full history of rejections so no triage reasoning is lost.
Archived rows leave the live sheet, which makes two things mandatory:

- **Dedup reads both.** `sheets.get_known_urls()` unions the live tab with its
  archive counterpart; without the archive half the next scrape would re-import
  every archived job. `job_finder.archive` raises when
  `GOOGLE_ARCHIVE_SHEET_ID` is unset rather than silently scraping the live
  sheet alone.
- **The report reads both.** `skills/report-job-market/scripts/pull.py` errors
  out if the archive id is missing — a live-only report would drop every
  archived rejection reason and make the market look far more receptive than it
  is.

The dedup lookback derives from `HOURS_OLD` (7 days at the default 36h) rather
than being hardcoded, so it cannot drift when `HOURS_OLD` changes.

`job_finder/archive.py` provides the plumbing — country tabs, appends with
read-back verification, archived-URL collection. `job_finder/cleanup.py` is the
command that moves rows; see [Cleanup](#cleanup).

## Cleanup

`cleanup.py` performs two separate operations, neither on by default, and neither
wired into CI — run them by hand at a session boundary:

```bash
python -m job_finder.cleanup --country denmark --archive-unsuitable --dry-run
python -m job_finder.cleanup --country denmark --archive-unsuitable
```

`--archive-unsuitable` copies `Not Suitable` rows to the archive spreadsheet and
then deletes them from the live sheet. It is safe to repeat: a row whose
`job_url` is already archived is skipped rather than duplicated.

`--purge-closed` deletes `Closed` rows outright and requires an explicit
`--one-time-migration` flag. It exists for the backlog that accumulated while
the availability checker still overwrote every status. Now that the checker only
touches `Suitable` rows, a `Closed` row is a job you wanted and are keeping —
running this again would delete exactly those.

Both operations skip rows carrying an application, nothing is deleted until the
archive append has been verified by read-back, and deletes run bottom-up in
contiguous batches so row numbers stay valid mid-run. `--dry-run` reports without
writing and `--limit` caps rows per tab.

**Do not run this while a triage or submit session is in flight.** Those
workflows address rows by absolute row number, and deleting rows shifts
everything beneath.

## Career Pages

`job_finder/career_pages.py` checks a fixed list of companies' own career pages
every 4 hours and appends matching roles to the Netherlands tab, alongside the
LinkedIn rows. It never reads LinkedIn.

```bash
python -m job_finder.career_pages --country netherlands --dry-run
python -m job_finder.career_pages --country netherlands --company "Booking.com" --dry-run
python -m job_finder.career_pages --country netherlands
```

The companies and their sources live in `job_finder/company_boards.py`. Each
entry names where the company's careers page gets its jobs:

| `ats` | Read from |
| --- | --- |
| `greenhouse`, `lever`, `ashby`, `smartrecruiters`, `workable`, `recruitee`, `personio`, `teamtailor`, `workday` | the public job-board feed behind the careers page, by `slug` (Workday also needs `extra.host` and `extra.site`) |
| `homerun`, `bamboohr`, `join`, `rss` | smaller boards and plain RSS/Atom feeds (`rss` takes `extra.url`) |
| `booking`, `capgemini`, `deloitte`, `optiver`, `gatsby` | a company's own jobs API, or a Gatsby site read from its sitemap |
| `html` | a careers page the company hosts itself, read without a browser: `extra.url`, optional `extra.link_pattern`, `extra.json_key` and `extra.headers` for listings served as HTML inside JSON |
| `unsupported` | no careers page readable without a browser; every run names it in the log instead of skipping it silently |

`extra.nl_only` marks a source whose roles are all in the Netherlands even when
a posting says only "Headquarters", "Remote", or nothing.

A feed is preferred over the page's HTML because it is the same list the page
shows, complete and structured, and it does not depend on JavaScript. To add a
company, find the feed behind its careers page, check that it returns jobs, and
add a `Board(...)`. Spell `company` as LinkedIn does, so the dedup below
recognises a role LinkedIn already imported. `tests/test_career_pages.py`
checks that every entry is well-formed.

A role is kept when:

- its title is in the SRE, platform, DevOps, infrastructure, cloud, or systems
  engineering family (`TITLE_INCLUDE_KEYWORDS`);
- it is not junior, an internship, or a manager or director role
  (`TITLE_EXCLUDE_KEYWORDS`);
- its location is in the Netherlands, or it is remote across Europe.

Only the most suitable of those are written. `job_finder/fit.py` sorts each
role by its title and description against the resume:

| Level | When | Written as |
| --- | --- | --- |
| strong | core SRE/platform/DevOps title, the description names 5+ of the resume's skills, no concerns | `⭐ Ultra Suitable` with the matched skills as `suitability_reason`, skipping triage |
| borderline | plausible but needs a read: peripheral title with broad overlap, thin overlap on a core title, 8-9 years, heavy AWS/Azure/GCP, or no description | blank status, `application_notes` says why, so triage decides |
| weak | required Dutch, no visa sponsorship, a security clearance, 10+ years, or little overlap | not written; the run log names it and the reason |

Roles the existing `TITLE_MISMATCH_KEYWORDS` rules reject are not written
either. The rules are a shortlist, not a suitability judgment: when they are
unsure, the role goes to triage rather than being starred or dropped.

Rows note their source in `application_notes`
(`source: career page (<ats>)`). Dedup is stricter than for the LinkedIn
scrape: on top of `job_url`, a role is skipped when the live or archive tab
already has a row with the same company and title. That catches the same role
imported from LinkedIn under a different URL.

One failing company is logged and skipped. The run ends with a per-company
table (jobs seen, matched, error) and exits non-zero when at least 30% of the
boards fail, so a broken source turns the Actions run red.

## Sheet Status Contract

Columns are defined in `job_finder/sheets.py`. The agent workflow uses these
fields consistently:

| Column | Meaning |
| --- | --- |
| `job_status` | Suitability and lifecycle status: `Suitable`, `⭐ Ultra Suitable`, `Not Suitable`, `Closed`, or `Applied` |
| `suitability_reason` | Sheet-visible explanation for a suitability decision |
| `application_result` | Application outcome: `Resume Send` on confirmed submission, later `Resume Reject` or `Online Meeting` once reconciled from email |
| `cover_letter_path` | Absolute path to the generated cover letter |
| `applied_at` | Sheet-local timestamp written after a confirmed submission |
| `application_notes` | Confirmation, blocker, or other application context |

`⭐ Ultra Suitable` marks a role on a target company's own careers page that
[Career Pages](#career-pages) shortlisted as a strong fit, or that triage found
suitable among its borderline ones. It counts as `Suitable` for availability
checks, applying (those rows go first), and reporting, and triage never
re-decides it. It must be one of the `job_status` dropdown options in the sheet.

A nonblank `application_result` means the row is already processed. A confirmed
submission sets `job_status` to `Applied` and `application_result` to
`Resume Send`.

After scraping and dedupe, titles matching a configured whole-word keyword
(`TITLE_MISMATCH_KEYWORDS` in `job_finder/config.py`) are pre-marked
`Not Suitable` with `title missmatch` as the reason. Those rows are still written
so the filter decision stays visible.

## GitHub Actions

`.github/workflows/scrape-countries.yml` schedules discovery for both the
Netherlands and Germany at minutes 08 and 38 of every UTC hour. It runs the
countries sequentially and alternates the first country. GitHub may delay
scheduled runs. Scheduled discovery defers when an earlier workflow is active
to protect pending manual or daily checks. Scheduled starts less than 15 minutes apart are
coalesced to avoid bursts after a long check. Availability checks run separately at 00:00 UTC for the
Netherlands and 02:00 UTC for Germany. Manual runs check the selected country
after discovery. Select `check_only` for one country to skip discovery and
Telegram, or select `all` for the same discovery run as the half-hour schedule.
Use `python -m job_finder.main --country all` for both countries locally.

The scheduled checker shares the LinkedIn cooldown and defers LinkedIn on
the first 429. It continues checking other hosts with exponential backoff,
honoring Retry-After. Three 429s per other host or a 30-minute cumulative wait
budget defer work to a later run. Actions caches deferred URL hashes and
host deadlines. On eviction the next run checks eligible rows in sheet order.
Coverage is active plus closed divided by all eligible rows, including deferred
rows. Below 80% the run emits a warning. Attempts include retries, while
attempted rows count each row once. Failed rows had inconclusive responses.

`.github/workflows/career-pages.yml` runs [Career Pages](#career-pages) at
minute 15 of every fourth hour (UTC). A manual run takes optional `dry_run` and
`company` inputs, and uses the same secrets as the scrape.

Required secrets: `GOOGLE_SERVICE_ACCOUNT_JSON` (the full JSON key content,
written to `service_account.json` at runtime), `GOOGLE_SHEET_NAME`,
`GOOGLE_SHEET_ID`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHANNEL_ID`.

Optional variables tune the availability check: `AVAILABILITY_CHECK_LIMIT` caps
rows checked per run, `AVAILABILITY_CHECK_SLEEP` sets the delay between URL
checks (workflow default 3s), `AVAILABILITY_RATE_LIMIT_COOLDOWN` overrides the
per-host cooldown after HTTP 429 (default 300s), and
`AVAILABILITY_WRITE_BATCH_SIZE` sets the write checkpoint size (default 100).

## Agent Skills

The skills in `skills/` are the agent layer on top of the Python pipeline;
`.codex/skills/` and `.claude/skills/` are discovery mirrors. Rebuild them after
adding or removing a skill:

```bash
bash setup-agent-skills.sh
```

Codex invokes a skill with `$skill-name`; in Claude, describe the task or name
the skill directly.

| Skill | Use it for |
| --- | --- |
| `triage-job-applications` | Review open rows against the resume and evidence; writes `Suitable`/`Not Suitable` with a reason |
| `submit-job-applications` | Apply to suitable rows: fills forms with the Simplify extension first and completes the rest, uploads materials, writes a cover letter into every cover-letter field, stops at the final submit for review, records the outcome only after confirmation |
| `gmail-job-application-reconcile` | Classify recent job-application email, sync defensible outcomes into `application_result`, and file the messages under the `Apply!` Gmail label |
| `report-job-market` | Analyze triaged rows, rejection reasons, demanded skills, and learning gaps into `wiki/reports/job-market-fit-report.md`; never writes back to Sheets |
| `write-referral-note` | Write the note a contact submits when referring the user: the referrer's honest voice, plain wording, and no phrases reused from the cover letter |
| `wiki-read` | Answer questions from the local wiki with page citations, without modifying it |
| `wiki-maintain` | Ingest a source or file a durable answer; updates pages, `wiki/index.md`, and the append-only `wiki/log.md` |
| `wiki-evolve` | Audit links, frontmatter, provenance, orphans, and contradictions; records repairs in `wiki/health.md` |

The application skills are intentionally sequential:

```text
scrape → triage → fill application (+ cover letter when the form asks) → user review → submit → record outcome
              │                                                                                      │
              │                                                            reconcile email outcomes ─┘
              └──────────────────── report market / maintain wiki ────────────────────┘
```

They use local-only candidate material, never invent experience or answers, do
not overwrite existing application artifacts, and never submit without the review
gate unless explicitly told to.

## Local Wiki

`raw/` stores immutable source material and `wiki/` the maintained markdown
knowledge layer; `AGENTS.md` is the full contract. To preview it with rendered
Markdown and Mermaid charts:

```bash
python serve_wiki.py
```

The server prints the local URL and picks a nearby free port if the default is
occupied.
