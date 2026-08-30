"""Stage 3 — enrich from the company website.

Three rules that hold throughout:
  - robots.txt is read before the first request to a host; a disallow
    means skipping, not looking for a way around.
  - Role addresses (info@, hello@) are preferred over named ones. A role
    mailbox belongs to the organisation and is not personal data under
    UK GDPR; a named address is, even when the company published it.
  - A failing site is recorded with a status, not raised — one dead
    domain must not end a run over hundreds.

Usage:
    python src/enrich.py --limit 50
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
import urllib.robotparser
from pathlib import Path
from urllib.parse import urljoin, urlparse

import pandas as pd
import requests
from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).parent))
from models import Prospect, from_dataframe_row, to_dataframe_rows  # noqa: E402
from rate_limiter import PerDomainDelay  # noqa: E402

log = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).parent.parent
HTML_CACHE = PROJECT_ROOT / "data" / "cache" / "html"

USER_AGENT = "yuken-prospector/1.0 (+https://github.com/O1eg2306/Yuken)"

PAGES_TO_TRY = ["", "/about", "/about-us", "/contact", "/contact-us", "/careers", "/team"]
MAX_PAGES_PER_SITE = 5

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
UK_PHONE_RE = re.compile(r"(?:\+44\s?|0)(?:\d\s?){9,10}\d")

ROLE_PREFIXES = {
    "info", "hello", "contact", "enquiries", "enquiry", "sales",
    "admin", "office", "mail", "team", "support", "hi", "ask",
}

# Each entry here is a real false positive the regex produced: retina
# image filenames, tracker addresses, JSON escape fragments.
EMAIL_BLOCKLIST_PARTS = {
    "noreply", "no-reply", "donotreply", "example.com", "sentry.io",
    "wixpress.com", "squarespace.com", "godaddy.com", "@2x.png",
    "@3x.png", ".jpg", ".png", ".svg", ".webp", "@sentry", "u003e",
}

HIRING_KEYWORDS = [
    "ai", "artificial intelligence", "automation", "data analyst",
    "data scientist", "machine learning", "digital transformation",
    "operations manager", "process improvement", "rpa", "power automate",
]


class SiteScraper:
    def __init__(self, delay: float = 1.5, timeout: int = 10, use_cache: bool = True):
        self.delay = PerDomainDelay(delay)
        self.timeout = timeout
        self.use_cache = use_cache
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self.stats = {"ok": 0, "robots_denied": 0, "failed": 0, "cache_hits": 0}

    def _robots_for(self, base_url: str):
        host = urlparse(base_url).netloc
        if host in self._robots:
            return self._robots[host]

        rp = urllib.robotparser.RobotFileParser()
        rp.set_url(urljoin(base_url, "/robots.txt"))
        try:
            self.delay.wait(host)
            rp.read()
        except Exception:
            # No robots.txt means no restrictions — the same assumption
            # every major crawler makes.
            rp = None
        self._robots[host] = rp
        return rp

    def may_fetch(self, url: str) -> bool:
        rp = self._robots_for(url)
        if rp is None:
            return True
        try:
            return rp.can_fetch(USER_AGENT, url)
        except Exception:
            return True

    def _cache_path(self, url: str) -> Path:
        parsed = urlparse(url)
        safe = (parsed.path.strip("/") or "index").replace("/", "_")[:80]
        return HTML_CACHE / parsed.netloc / f"{safe}.html"

    def fetch(self, url: str) -> str | None:
        cache_file = self._cache_path(url)
        if self.use_cache and cache_file.exists():
            self.stats["cache_hits"] += 1
            return cache_file.read_text(encoding="utf-8", errors="ignore")

        self.delay.wait(urlparse(url).netloc)
        try:
            r = self.session.get(url, timeout=self.timeout, allow_redirects=True)
            if r.status_code != 200:
                return None
            if "text/html" not in r.headers.get("Content-Type", ""):
                return None
            html = r.text
        except requests.RequestException:
            return None

        if self.use_cache:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(html, encoding="utf-8", errors="ignore")
        return html

    def scrape_site(self, base_url: str) -> tuple[dict[str, str], str | None]:
        """Returns (pages, refusal_reason)."""
        if not self.may_fetch(base_url):
            self.stats["robots_denied"] += 1
            return {}, "robots.txt disallows crawling"

        pages: dict[str, str] = {}
        for path in PAGES_TO_TRY:
            if len(pages) >= MAX_PAGES_PER_SITE:
                break
            url = urljoin(base_url, path) if path else base_url
            # Checked per path: robots.txt may allow / but disallow /careers.
            if not self.may_fetch(url):
                continue
            if html := self.fetch(url):
                pages[path or "/"] = html

        if not pages:
            self.stats["failed"] += 1
            return {}, "site unreachable or not HTML"

        self.stats["ok"] += 1
        return pages, None


def is_valid_email(email: str) -> bool:
    low = email.lower()
    if any(bad in low for bad in EMAIL_BLOCKLIST_PARTS):
        return False
    if len(email) > 100 or email.count("@") != 1:
        return False
    local, _, domain = email.partition("@")
    return bool(local) and "." in domain and not domain.endswith(".")


def is_role_email(email: str) -> bool:
    local = email.split("@")[0].lower()
    return local in ROLE_PREFIXES or any(local.startswith(p) for p in ROLE_PREFIXES)


def extract_emails(pages: dict[str, str]) -> tuple[str | None, bool]:
    """Returns (address, is_personal). mailto: links are checked first —
    they are declared intent, whereas a regex only matches a shape and
    happily returns things like logo@2x.png."""
    found: set[str] = set()
    for html in pages.values():
        soup = BeautifulSoup(html, "html.parser")

        for a in soup.select('a[href^="mailto:"]'):
            addr = a["href"].removeprefix("mailto:").split("?")[0].strip()
            if is_valid_email(addr):
                found.add(addr.lower())

        for match in EMAIL_RE.findall(soup.get_text(" ")):
            if is_valid_email(match):
                found.add(match.lower())

    if not found:
        return None, False

    # sorted() for determinism: set iteration order is not guaranteed,
    # and two runs on the same data must pick the same address.
    role = sorted([e for e in found if is_role_email(e)])
    if role:
        return role[0], False
    return sorted(found)[0], True


def extract_phone(pages: dict[str, str]) -> str | None:
    for html in pages.values():
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.select('a[href^="tel:"]'):
            phone = a["href"].removeprefix("tel:").strip()
            if len(re.sub(r"\D", "", phone)) >= 10:
                return phone
        if match := UK_PHONE_RE.search(soup.get_text(" ")):
            return match.group().strip()
    return None


def extract_linkedin(pages: dict[str, str]) -> str | None:
    for html in pages.values():
        for a in BeautifulSoup(html, "html.parser").select('a[href*="linkedin.com/company"]'):
            return a["href"].split("?")[0]
    return None


def estimate_team_size(pages: dict[str, str]) -> int | None:
    """Counts repeated card elements on /team. Crude by design — flagged as
    an estimate and weighted modestly in scoring."""
    html = pages.get("/team")
    if not html:
        return None
    soup = BeautifulSoup(html, "html.parser")

    best = 0
    for selector in ("article", ".team-member", ".member", ".staff", ".person", ".card"):
        count = len(soup.select(selector))
        if 2 <= count <= 200:
            best = max(best, count)

    if best == 0:
        headings = len(soup.select("h3, h4"))
        if 2 <= headings <= 200:
            best = headings

    return best or None


def extract_hiring_signals(pages: dict[str, str]) -> tuple[bool, list[str]]:
    html = pages.get("/careers")
    if not html:
        return False, []
    text = BeautifulSoup(html, "html.parser").get_text(" ").lower()
    return True, [kw for kw in HIRING_KEYWORDS if kw in text]


def enrich_one(p: Prospect, scraper: SiteScraper) -> Prospect:
    if not p.website:
        p.status = "no_website"
        return p

    pages, refusal = scraper.scrape_site(p.website)
    if refusal:
        p.status = "robots_denied" if "robots" in refusal else "scrape_failed"
        p.skip_reason = refusal
        return p

    email, is_personal = extract_emails(pages)
    if email:
        p.email = email
        p.is_personal_email = is_personal
        p.note_source("email", f"website:{p.domain}")

    if phone := extract_phone(pages):
        p.phone = phone
        p.note_source("phone", f"website:{p.domain}")

    if linkedin := extract_linkedin(pages):
        p.linkedin_url = linkedin
        p.note_source("linkedin_url", f"website:{p.domain}")

    if team_size := estimate_team_size(pages):
        p.team_size_estimate = team_size
        p.note_source("team_size_estimate", f"website:{p.domain}/team (estimate)")

    has_careers, signals = extract_hiring_signals(pages)
    p.has_careers_page = has_careers
    p.hiring_signals = signals
    if signals:
        p.note_source("hiring_signals", f"website:{p.domain}/careers")

    p.status = "ok"
    return p


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 3: enrich from company websites")
    parser.add_argument("--input", default=str(PROJECT_ROOT / "data" / "interim" / "with_domains.csv"))
    parser.add_argument("--output", default=str(PROJECT_ROOT / "data" / "interim" / "enriched.csv"))
    parser.add_argument("--limit", type=int)
    parser.add_argument("--delay", type=float, default=1.5, help="Seconds between requests per host")
    parser.add_argument("--no-cache", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")

    df = pd.read_csv(args.input)
    prospects = [from_dataframe_row(r) for r in df.to_dict("records")]
    if args.limit:
        prospects = prospects[: args.limit]

    scraper = SiteScraper(delay=args.delay, use_cache=not args.no_cache)
    log.info("Enriching %d organisations (%d with a website)",
             len(prospects), sum(1 for p in prospects if p.website))

    for i, p in enumerate(prospects, 1):
        enrich_one(p, scraper)
        if i % 25 == 0 or i == len(prospects):
            log.info("  %d/%d", i, len(prospects))

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(to_dataframe_rows(prospects)).to_csv(out_path, index=False)

    with_email = sum(1 for p in prospects if p.email)
    personal = sum(1 for p in prospects if p.is_personal_email)
    log.info("")
    log.info("Crawled:          %d", scraper.stats["ok"])
    log.info("robots denied:    %d", scraper.stats["robots_denied"])
    log.info("Unreachable:      %d", scraper.stats["failed"])
    log.info("Emails found:     %d (%d named)", with_email, personal)
    log.info("Written to %s", out_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
