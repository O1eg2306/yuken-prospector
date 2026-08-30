# Data collection: legal basis and practice

This system collects data on UK companies, so it operates under UK GDPR and
the Data Protection Act 2018. This document records what is collected, on
what basis, and how to remove a record.

It exists because a business that sends outreach from this data inherits the
responsibility for it. A list assembled without regard to these rules is a
liability rather than an asset.

> Not legal advice — a record of the technical decisions taken. Check the
> [ICO direct marketing guidance](https://ico.org.uk/for-organisations/direct-marketing-and-privacy-and-electronic-communications/)
> before any commercial outreach.

## What is collected

| Data | Personal? | Source |
|---|---|---|
| Company name, number, SIC codes, registered address | no | Companies House |
| Incorporation date, status | no | Companies House |
| Role mailbox (`info@`, `hello@`) | no | company website |
| Company phone, company LinkedIn | no | company website |
| Team size estimate | no | company website |
| **Named mailbox (`firstname.lastname@`)** | **yes** | company website |

Deliberately **not** collected: employee names and titles, personal phone
numbers, home addresses, director details from the register (dates of birth,
addresses), social profiles, anything behind a login.

Director details are publicly available and technically trivial to pull. The
system doesn't, because they aren't needed for B2B outreach and carry
meaningful risk.

## Role vs named addresses

This distinction drives the logic in `enrich.py`.

A **role mailbox** belongs to the organisation, not a person, and is not
personal data. A **named address** identifies an individual and is personal
data — even when the company published it themselves.

So the system:

1. Always prefers a role address where one exists
2. Stores named addresses with `is_personal_email=True`
3. Reduces the score weight for such records
4. Adds "named contact — check lawful basis before outreach" to the rationale

Practically, mail to `info@` reaches the same person and raises no questions.

## Basis for processing

B2B contact data is normally processed under **legitimate interest**
(Article 6(1)(f) UK GDPR), which requires a three-part test:

1. **Purpose** — offering training services to companies that match the
   profile. A legitimate commercial purpose.
2. **Necessity** — contact details are required to make contact, and only
   the minimum is collected.
3. **Balance** — the data was published by the companies themselves for
   business contact; role addresses don't touch private life.

Email outreach in the UK is separately governed by PECR. Corporate
subscribers (companies, LLPs) fall under an exemption, but the sender must
remain identifiable and offer opt-out in every message.

## Removing a record

```bash
grep -i "example@company.co.uk" data/output/prospects.csv
```

Then delete the record from wherever it was loaded, and add the company
number to a suppression list.

> **Not yet implemented:** `config/suppression.txt` is not read by the
> pipeline. This is the first thing to add before any real outreach —
> without it the next run reinstates a deleted record. Documented here
> rather than left silent.

## Crawling practice

- `robots.txt` is read before the first request to a host; a disallow means
  the host is skipped and the reason recorded
- Minimum 1.5 seconds between requests to the same host
- `User-Agent` identifies the project and links to this repository, so a site
  owner can see who called and get in touch
- Maximum 5 pages per site
- Public pages only — no logins, no captchas, no paywalls

## Storage

Collected data lives in `data/` and is listed in `.gitignore` — it does not
enter the repository. HTML cache expires after 7 days. Companies House
profiles are cached indefinitely but contain no personal data.

Before publishing:

```bash
git log -p | grep -iE "api[_-]?key|secret|token"    # must be empty
git ls-files | grep -E "\.csv$"                      # no exports
```

## Deliberately out of scope

- **SMTP verification** of addresses — technically checks a mailbox exists,
  but means connecting to a third-party mail server with no intent to
  correspond. Grey area, and a reliable route to blocklisting.
- **LinkedIn scraping** — prohibited by their terms.
- **Captcha and paywall circumvention.**
- **Breach data** — availability doesn't make use lawful.
