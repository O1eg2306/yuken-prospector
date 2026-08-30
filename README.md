# YUKEN Prospector

Automated B2B lead generation pipeline built on UK public data sources.

**One run:** 295 organisations pulled from Companies House → 218 websites resolved → 161 crawled → 73 contacts extracted (51 role-based, 22 named) → scored with a written rationale per record.

Cost: **3 API requests, 21 minutes**, unattended. The manual equivalent is 15–20 minutes per company — roughly 75 hours.

## Problem

Outbound B2B sales starts with research: find the company, check the register, find the website, find a contact, work out why they'd care, log it. For a few hundred targets that's weeks of work — and it isn't reproducible.

## How it works

Four stages, each reading and writing CSV:

```
Companies House → domain lookup → site scrape → scoring
```

Stages run independently, so any one can be re-run without repeating the others — and intermediate files can be opened and checked by eye.

## Quick start

```bash
git clone https://github.com/O1eg2306/Yuken.git
cd Yuken
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env               # add your CH_API_KEY
python3 src/run_pipeline.py --sectors recruitment --limit 100
```

Sectors, SIC codes, filters and scoring weights live in `config/targets.yaml` — retargeting the search needs no code changes.

## Results

Run across recruitment, accountancy and consultancy — London and surrounding area:

| | |
|---|---|
| Organisations collected | 295 (after deduplication) |
| Website resolved | 218 (74%) |
| — crawled successfully | 161 |
| — blocked by robots.txt | 57 |
| — timed out | 1 |
| No website found | 77 |
| Contacts extracted | 73 (51 role-based, 22 named) |
| Score range | 18–93, mean 38.9 |
| **Companies House requests** | **3** |
| **Wall-clock time** | **21 min** |

Three requests covers 295 organisations because `advanced-search` returns 100 records per call and usually includes SIC codes and incorporation dates — the per-company profile endpoint is only called when those are missing. Runtime is dominated by the 1.5s-per-domain politeness delay while crawling, not by API calls.

Sample rationale, generated for the top-scoring record:

> Accountancy practice (~35 staff). Hiring in: AI — budget and growth signals. Document processing takes up most of the team's time.

## Limitations

Found by manually checking output, not assumed upfront.

**False positives in domain lookup.** Short generic domains beat the real sites of micro-agencies: `RECRUITMENT SYNERGY LTD` → `recruitment.com`, `CONCORDIA RECRUITMENT GROUP` → `concordia.com`. Title matching doesn't reject them because the keyword genuinely appears on the page.

**Trading names.** Companies often operate under a brand that differs from the registered name — `ASLING ASSOCIATES LTD` trades as ProFind Property Recruitment and owns `profindpropertyrecruitment.co.uk`. Public data doesn't link the two, so this class of company can't be resolved at all.

**Dead domains.** `JBE SEARCH LIMITED` publishes `jbesearch.com` on LinkedIn; the domain times out.

**The robots.txt rejection rate is inflated** by the false positives above — large sites have strict crawl rules, micro-agency sites usually have no robots.txt at all.

**Rate limiting is insurance, not a binding constraint at this scale.** The sliding-window limiter never fired: 3 requests against a 600-per-5-minutes quota. It matters once profile lookups are needed, where cost scales linearly with company count.

**Team size is a rough estimate** (counts cards on `/team`) and **JavaScript-rendered sites return empty HTML** — both flagged in the data rather than hidden.

## Data sources

- **Companies House Public Data API** — 600 requests / 5 min, throttled to 550 with a sliding window; company profiles cached indefinitely.
- **Company websites** — `robots.txt` checked before the first request, 1.5s delay per host, identifying User-Agent, max 5 pages per site, HTML cached for 7 days.

Role addresses (`info@`, `hello@`) are preferred over named ones: they belong to the organisation rather than an individual and aren't personal data under UK GDPR. Named addresses are stored with a flag and surfaced in the rationale. See [`docs/compliance.md`](docs/compliance.md).

## Next

**CRM sync** — push scored prospects to Airtable with idempotent upsert, keeping machine-written fields separate from human-tracked ones (stage, last contacted, notes) so a re-run never overwrites outreach history.

Then: tighten domain-to-company matching, which is the main source of error · Playwright for JS-rendered sites · job ads as a growth signal · honour `Retry-After` instead of fixed backoff.

## Development

```bash
pytest tests/ -v          # 20 tests
```

Tests cover pure functions: scoring, rationale generation, deduplication, key normalisation. Network calls aren't mocked — on a short build, manually validating real output surfaced more genuine problems than a mock would have.

Accuracy of domain resolution can be measured rather than guessed:

```bash
python3 src/domain_resolver.py --validate 30      # export a sample
# mark is_correct y/n by hand in docs/validation_sample.csv
python3 src/domain_resolver.py --score-validation
```

MIT
