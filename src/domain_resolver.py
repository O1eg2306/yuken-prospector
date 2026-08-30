"""Stage 2 — resolve a company name to its website.

The weakest part of the system, and worth being honest about: Companies
House holds no web addresses, and there is no general solution to
"registered name -> domain" using public data alone.

  Level 1 (high)   — normalise the name, try candidate domains, require
                     both HTTP 200 and a name match in the page title.
                     The title check is essential: acme.co.uk may well
                     belong to a different Acme.
  Level 2 (medium) — search results, minus aggregators, which dominate
                     the results for registered company names.

Coverage is not accuracy. Only manual checking gives accuracy:
    python src/domain_resolver.py --validate 30
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from pathlib import Path
from urllib.parse import quote_plus, urlparse

import pandas as pd
import requests
from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).parent))
from models import Prospect, from_dataframe_row, to_dataframe_rows  # noqa: E402
from rate_limiter import PerDomainDelay  # noqa: E402

log = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).parent.parent
CACHE_FILE = PROJECT_ROOT / "data" / "cache" / "domains.json"

LEGAL_SUFFIXES = {
    "ltd", "limited", "llp", "plc", "lp", "cic", "uk", "group",
    "holdings", "co", "company", "the", "and",
}

# These dominate search results for registered company names and are
# never the company's own site.
AGGREGATOR_DOMAINS = {
    "endole.co.uk", "companieslist.co.uk", "company-information.service.gov.uk",
    "find-and-update.company-information.service.gov.uk", "linkedin.com",
    "facebook.com", "twitter.com", "x.com", "instagram.com", "yell.com",
    "bizdb.co.uk", "companycheck.co.uk", "opencorporates.com", "crunchbase.com",
    "glassdoor.com", "indeed.com", "trustpilot.com", "yelp.com", "wikipedia.org",
    "youtube.com", "tiktok.com", "duckduckgo.com", "google.com", "bing.com",
}

USER_AGENT = "yuken-prospector/1.0 (+https://github.com/O1eg2306/Yuken)"


def normalise_name(company_name: str) -> list[str]:
    """'ACME DIGITAL SOLUTIONS LTD' -> ['acmedigitalsolutions', 'acme-digital-solutions',
    'acmedigital', 'acme'] — companies often register a shortened domain."""
    name = re.sub(r"\([^)]*\)", " ", company_name.lower())
    name = re.sub(r"[^a-z0-9\s-]", " ", name)
    words = [w for w in name.split() if w and w not in LEGAL_SUFFIXES]
    if not words:
        return []

    variants = ["".join(words)]
    if len(words) > 1:
        variants.append("-".join(words))
    if len(words) > 2:
        variants.append("".join(words[:2]))
    if len(words) > 1:
        variants.append(words[0])

    return [v for v in dict.fromkeys(variants) if len(v) >= 3]


def name_tokens(company_name: str) -> set[str]:
    name = re.sub(r"[^a-z0-9\s]", " ", company_name.lower())
    return {w for w in name.split() if w not in LEGAL_SUFFIXES and len(w) > 2}


def title_matches(html: str, company_name: str) -> bool:
    """Half the significant words is the threshold — exact equality fails
    because 'Acme Digital Solutions Ltd' lives at a site titled 'Acme Digital'."""
    tokens = name_tokens(company_name)
    if not tokens:
        return False

    soup = BeautifulSoup(html, "html.parser")
    haystack = " ".join(
        filter(None, [
            soup.title.string if soup.title else "",
            (soup.find("meta", attrs={"name": "description"}) or {}).get("content", ""),
            soup.h1.get_text() if soup.h1 else "",
        ])
    ).lower()

    return sum(1 for t in tokens if t in haystack) >= max(1, len(tokens) // 2)


class DomainResolver:
    def __init__(self, use_search: bool = True, delay: float = 1.5):
        self.use_search = use_search
        self.delay = PerDomainDelay(delay)
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self.cache: dict[str, dict] = {}
        if CACHE_FILE.exists():
            self.cache = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        self.stats = {"level1": 0, "level2": 0, "not_found": 0, "cache_hits": 0}

    def save_cache(self) -> None:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(self.cache, ensure_ascii=False, indent=1), encoding="utf-8")

    def _try_url(self, url: str, company_name: str) -> bool:
        self.delay.wait(urlparse(url).netloc)
        try:
            r = self.session.get(url, timeout=10, allow_redirects=True)
            if r.status_code != 200 or len(r.text) < 200:
                return False
            return title_matches(r.text, company_name)
        except requests.RequestException:
            return False

    def resolve_level1(self, company_name: str) -> str | None:
        for stem in normalise_name(company_name):
            for tld in (".co.uk", ".com", ".uk", ".io"):
                url = f"https://{stem}{tld}"
                if self._try_url(url, company_name):
                    return url
        return None

    def resolve_level2(self, company_name: str) -> str | None:
        """Search-results parsing is fragile — the markup can change at any
        time, at which point this silently stops finding anything. Per-level
        stats are logged so a sudden drop is visible."""
        query = quote_plus(f"{company_name} official website")
        self.delay.wait("duckduckgo.com")
        try:
            r = self.session.post("https://html.duckduckgo.com/html/", data={"q": query}, timeout=15)
            if r.status_code != 200:
                return None

            for link in BeautifulSoup(r.text, "html.parser").select("a.result__a")[:5]:
                host = urlparse(link.get("href", "")).netloc.lower().removeprefix("www.")
                if not host or any(host.endswith(a) for a in AGGREGATOR_DOMAINS):
                    continue
                candidate = f"https://{host}"
                if self._try_url(candidate, company_name):
                    return candidate
        except requests.RequestException as e:
            log.debug("search failed for %s: %s", company_name, e)
        return None

    def resolve(self, company_name: str) -> tuple[str | None, str | None]:
        if company_name in self.cache:
            self.stats["cache_hits"] += 1
            cached = self.cache[company_name]
            return cached.get("url"), cached.get("confidence")

        url = self.resolve_level1(company_name)
        confidence = "high" if url else None

        if not url and self.use_search:
            url = self.resolve_level2(company_name)
            confidence = "medium" if url else None

        if confidence == "high":
            self.stats["level1"] += 1
        elif confidence == "medium":
            self.stats["level2"] += 1
        else:
            self.stats["not_found"] += 1

        self.cache[company_name] = {"url": url, "confidence": confidence}
        return url, confidence


def resolve_all(prospects: list[Prospect], resolver: DomainResolver) -> list[Prospect]:
    for i, p in enumerate(prospects, 1):
        url, confidence = resolver.resolve(p.company_name)
        if url:
            p.website = url
            p.website_confidence = confidence
            p.note_source("website", f"domain_resolver:{confidence}")
        else:
            p.status = "no_website"
            p.skip_reason = "no domain resolved at either level"

        if i % 25 == 0 or i == len(prospects):
            log.info("  %d/%d", i, len(prospects))
            resolver.save_cache()

    resolver.save_cache()
    return prospects


def make_validation_sample(prospects: list[Prospect], n: int, out_path: Path) -> None:
    """Export a random sample for manual checking — the one part of this
    pipeline that cannot be automated, and the only source of a real
    accuracy figure."""
    import random

    with_site = [p for p in prospects if p.website]
    sample = random.sample(with_site, min(n, len(with_site)))

    rows = [{
        "company_number": p.company_number,
        "company_name": p.company_name,
        "website": p.website,
        "confidence": p.website_confidence,
        "is_correct": "",  # fill in by hand: y / n
    } for p in sample]

    out_path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_csv(out_path, index=False)
    log.info("Sample of %d written to %s", len(rows), out_path)
    log.info("Fill in is_correct (y/n), then run --score-validation")


def score_validation(path: Path) -> None:
    df = pd.read_csv(path)
    done = df[df["is_correct"].astype(str).str.lower().isin(["y", "n"])]
    if done.empty:
        log.error("is_correct is empty — check the sample by hand first")
        return

    correct = (done["is_correct"].astype(str).str.lower() == "y").sum()
    log.info("Checked:   %d", len(done))
    log.info("Correct:   %d", correct)
    log.info("Precision: %.1f%%", 100 * correct / len(done))

    for conf in ("high", "medium"):
        subset = done[done["confidence"] == conf]
        if not subset.empty:
            c = (subset["is_correct"].astype(str).str.lower() == "y").sum()
            log.info("  %-7s %d/%d = %.1f%%", conf, c, len(subset), 100 * c / len(subset))


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 2: company name -> website")
    parser.add_argument("--input", default=str(PROJECT_ROOT / "data" / "raw" / "companies.csv"))
    parser.add_argument("--output", default=str(PROJECT_ROOT / "data" / "interim" / "with_domains.csv"))
    parser.add_argument("--no-search", action="store_true", help="Level 1 only")
    parser.add_argument("--validate", type=int, metavar="N", help="Export N records for manual check")
    parser.add_argument("--score-validation", action="store_true")
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
    validation_path = PROJECT_ROOT / "docs" / "validation_sample.csv"

    if args.score_validation:
        score_validation(validation_path)
        return 0

    if args.validate:
        df = pd.read_csv(args.output)
        make_validation_sample([from_dataframe_row(r) for r in df.to_dict("records")],
                               args.validate, validation_path)
        return 0

    df = pd.read_csv(args.input)
    prospects = [from_dataframe_row(r) for r in df.to_dict("records")]
    if args.limit:
        prospects = prospects[: args.limit]

    resolver = DomainResolver(use_search=not args.no_search)
    log.info("Resolving domains for %d organisations...", len(prospects))
    prospects = resolve_all(prospects, resolver)

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(to_dataframe_rows(prospects)).to_csv(out_path, index=False)

    s = resolver.stats
    log.info("")
    log.info("Level 1 (high):   %d", s["level1"])
    log.info("Level 2 (medium): %d", s["level2"])
    log.info("Not found:        %d", s["not_found"])
    log.info("From cache:       %d", s["cache_hits"])
    log.info("")
    log.info("That is coverage, not accuracy. For accuracy: --validate 30")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
