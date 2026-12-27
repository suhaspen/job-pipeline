# Design notes

How the pipeline is built and why. Measured results are in the
[README](../README.md#results) and [`metrics.json`](metrics.json). Several
features here are affected by the state lost between runs; see
[Known issues](../README.md#known-issues).

## Architecture

```mermaid
flowchart TD
    S1["simplify-newgrad<br/>JSON"]
    S2["speedyapply-swe<br/>Markdown tables"]
    S3["speedyapply-ai<br/>Markdown tables"]
    S4["ats<br/>Greenhouse, Lever and Ashby boards"]

    S1 & S2 & S3 & S4 --> CACHE["Conditional GET<br/>skips anything unchanged"]
    CACHE --> GATE{"Eligibility and<br/>discipline filters"}
    GATE -->|rejected| EXC[("Sample committed<br/>to data/audit")]
    GATE -->|kept| NORM["Normalize company, title,<br/>location and term"]
    NORM --> KEY["Dedupe key<br/>from those four fields"]
    KEY --> BASE{"Known before<br/>launch?"}
    BASE -->|yes| SUPP["Counted, never alerted"]
    BASE -->|no| SCORE["Rule-based score"]
    SCORE -.->|not switched on| LLM["LLM score<br/>falls back to the rules"]
    LLM -.-> TIER
    SCORE --> TIER["Assign tier"]
    TIER --> OUT1["Tier 1: phone alert"]
    TIER --> OUT2["Tiers 2 and 3: daily digest"]
    TIER --> OUT3["All: INDEX.md, INDEX-by-score.md<br/>and optional Google Sheet"]
```

## Where to find each part

| Feature | Code |
|---|---|
| Conditional requests | `HttpClient.get` in `sources/base.py`, `HttpCache` in `httpcache.py` |
| Company board list and checker | `companies.json`, `verify-companies` in `cli.py` |
| Normalization and dedupe key | `normalize_raw`, `make_dedupe_key` and `make_id` in `normalize.py` |
| Eligibility and discipline filters | `triage/prefilter.py`, `triage/discipline.py` |
| Scoring and tiers | `heuristic_score` and `assign_tier` in `triage/scorer.py` |
| LLM scoring, not used in production | `Scorer` in `triage/scorer.py` |
| Quiet hours and alert cap | `decide` in `notify/constraints.py` |
| Feed health alarms | `evaluate_source` in `health.py` |
| Export and rebuild | `write` and `restore` in `export.py` |
| Secrets kept out of committed reports | `scrub.py`, `tests/test_scrub.py` |

Paths are relative to `src/jobpipe/` unless they start elsewhere.

## Data model

One SQLite file, rebuilt at the start of every production run. `data/postings.jsonl`
and `data/baseline.txt` are the permanent record, because SQLite rewrites a large
binary file for a one-row change and git cannot diff it.

| Table | Purpose | Kept between production runs |
|---|---|---|
| `postings` | One row per job. Keeps the link used to apply and the link the feed gave, because feeds often point to a careers page | Yes, from `postings.jsonl` |
| `baseline` | Ids known before launch, never alerted on | Yes, from `baseline.txt` |
| `suppressions` | New postings that matched a baseline id, to catch over-eager dedupe | No, but a sample goes to `data/audit/` |
| `excluded` | What the filters rejected and why | No, but a sample goes to `data/audit/` |
| `sightings` | When each posting was last missing from its feed, for expiry | No |
| `runs` | Past run reports, for the health alarms | No, though each report is in git history |
| `notifications` | Alerts sent, for the hourly cap | No |
| `score_cache` | LLM scores, to avoid paying twice | No |

The validators for conditional requests live in a separate file,
`data/http-cache.db`, which `actions/cache` carries between runs. How often each
feed answered "not modified" is under `conditional_requests` in `metrics.json`.

## Schedule

The cron entries are in `.github/workflows/poll.yml`: most often on weekday
mornings, Pacific time, and every four hours overnight and on weekends.
`tests/test_workflows.py` checks that no two entries overlap.

The schedule was sized for a private repository's monthly allowance of Actions
minutes. The repository is now public, where standard runners are free, so that
limit no longer applies. The schedule has not been changed. What limits it in
practice is GitHub, which skips scheduled runs under load.
`delivery.by_month` in `metrics.json` tracks how many arrive.

The weekday band comes from `jobpipe posting-hours`, which uses only the company
boards. The other feeds do not all publish exact times, and including them
creates peaks that are not real.

## Filtering

The filters decide whether a role is the right kind of job, not how good it is.
They are lenient on purpose. A wrongly dropped posting is invisible, while a
wrongly kept one costs a row and scores low. Company boards list every opening at
every level, so they get a stricter version.

## Scoring

Points come from term, discipline, target company, location and freshness. The
tier follows from the score:

| Condition, checked in order | Tier | Delivery |
|---|---|---|
| Any hard disqualifier | 3 | Digest |
| Target company and at least `TIER1_SCORE` | 1 | Phone alert |
| New grad, target company and at least `TIER1_NEWGRAD_TARGET_SCORE` | 1 | Phone alert |
| At least `TIER2_SCORE` | 2 | Digest |
| Anything else | 3 | Digest |

Alerts during quiet hours arrive silently instead of being dropped. Alerts over
the hourly cap move to the digest instead of queueing.

### The LLM stage

This stage is built and tested, and has made no production calls. The production
workflow has no API key on purpose. If switched on, it would score only postings
whose rule-based score reaches `LLM_FLOOR`. A rate limit, timeout or unreadable
reply falls back to the rule-based score, so an outage cannot lose a posting, and
fallback scores are not cached.
