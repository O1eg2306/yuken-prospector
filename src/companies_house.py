"""Stage 1 — collect organisations from the Companies House Public Data API.

Docs: https://developer-specs.company-information.service.gov.uk/

Two things worth knowing before reading this:
  - Auth is HTTP Basic with the API key as the *username* and an empty
    password. Not a Bearer token.
  - advanced-search returns 100 records per call and usually includes SIC
    codes and incorporation date, so the per-company profile endpoint is
    only hit when those are missing. That endpoint is what burns quota.

Usage:
    python src/companies_house.py --sectors recruitment --limit 100
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import requests
import yaml
from requests.auth import HTTPBasicAuth
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

sys.path.insert(0, str(Path(__file__).parent))
from models import Prospect, to_dataframe_rows  # noqa: E402
from rate_limiter import SlidingWindowRateLimiter  # noqa: E402

log = logging.getLogger(__name__)

BASE_URL = "https://api.company-information.service.gov.uk"
PROJECT_ROOT = Path(__file__).parent.parent
CACHE_DIR = PROJECT_ROOT / "data" / "cache" / "ch"

USER_AGENT = "yuken-prospector/1.0 (+https://github.com/O1eg2306/Yuken)"


class RateLimitedError(Exception):
    """429 or 5xx — transient, worth retrying. Other 4xx are not."""


class CompaniesHouseClient:
    def __init__(self, api_key: str, max_calls: int = 550, period: float = 300.0):
        if not api_key:
            raise ValueError(
                "Missing Companies House key. Put CH_API_KEY in .env — "
                "get one at developer.company-information.service.gov.uk"
            )
        self.auth = HTTPBasicAuth(api_key, "")
        # Documented limit is 600/5min; 550 leaves headroom for retries.
        self.limiter = SlidingWindowRateLimiter(max_calls, period, name="companies_house")
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        self.stats = {"requests": 0, "cache_hits": 0, "rate_limit_waits": 0.0}

    @retry(
        retry=retry_if_exception_type((RateLimitedError, requests.exceptions.ConnectionError)),
        wait=wait_exponential(multiplier=2, min=2, max=60),
        stop=stop_after_attempt(4),
        reraise=True,
    )
    def _get(self, path: str, params: dict | None = None) -> dict:
        self.stats["rate_limit_waits"] += self.limiter.acquire()
        self.stats["requests"] += 1

        resp = self.session.get(f"{BASE_URL}{path}", params=params, auth=self.auth, timeout=30)

        if resp.status_code == 429:
            log.warning("429, Retry-After=%s", resp.headers.get("Retry-After"))
            raise RateLimitedError(f"429 on {path}")
        if resp.status_code >= 500:
            raise RateLimitedError(f"{resp.status_code} on {path}")

        resp.raise_for_status()
        return resp.json()

    def advanced_search(
        self,
        sic_codes: list[str],
        location: str | None = None,
        incorporated_from: str | None = None,
        company_status: str = "active",
        limit: int = 100,
        page_size: int = 100,
    ) -> list[dict]:
        items: list[dict] = []
        start_index = 0

        while len(items) < limit:
            params = {
                "sic_codes": ",".join(sic_codes),
                "company_status": company_status,
                "size": min(page_size, limit - len(items)),
                "start_index": start_index,
            }
            if location:
                params["location"] = location
            if incorporated_from:
                params["incorporated_from"] = incorporated_from

            data = self._get("/advanced-search/companies", params)
            page = data.get("items", [])
            if not page:
                break

            items.extend(page)
            start_index += len(page)
            log.info("  collected %d (total available: %s)", len(items), data.get("hits", "?"))

            # A short page means the result set is exhausted; without this we
            # spend one more request just to get an empty response.
            if len(page) < params["size"]:
                break

        return items[:limit]

    def get_company_profile(self, company_number: str) -> dict | None:
        """Cached indefinitely — registered details change once in years,
        while API quota is the scarce resource."""
        cache_file = CACHE_DIR / f"{company_number}.json"
        if cache_file.exists():
            self.stats["cache_hits"] += 1
            return json.loads(cache_file.read_text(encoding="utf-8"))

        try:
            profile = self._get(f"/company/{company_number}")
        except requests.exceptions.HTTPError as e:
            # Companies can be dissolved between indexing and lookup.
            log.warning("profile %s unavailable: %s", company_number, e)
            return None

        cache_file.write_text(json.dumps(profile, ensure_ascii=False), encoding="utf-8")
        return profile


def sector_for_sic(sic_codes: list[str], sectors: dict) -> str | None:
    for name, cfg in sectors.items():
        if set(sic_codes) & set(cfg.get("sic_codes", [])):
            return name
    return None


def collect(
    client: CompaniesHouseClient,
    config: dict,
    sector_names: list[str],
    limit_per_sector: int,
    fetch_profiles: bool = True,
) -> list[Prospect]:
    sectors = config["sectors"]
    filters = config.get("filters", {})
    prospects: list[Prospect] = []
    seen: set[str] = set()

    for sector_name in sector_names:
        if sector_name not in sectors:
            log.error("sector '%s' not found in targets.yaml — skipping", sector_name)
            continue

        sic_codes = sectors[sector_name]["sic_codes"]
        log.info("Sector '%s' (SIC: %s)", sector_name, ", ".join(sic_codes))

        for item in client.advanced_search(
            sic_codes=sic_codes,
            location=filters.get("location"),
            incorporated_from=filters.get("incorporated_from"),
            company_status=filters.get("company_status", "active"),
            limit=limit_per_sector,
        ):
            number = str(item.get("company_number", "")).strip()
            if not number or number in seen:
                continue
            seen.add(number)

            address = item.get("registered_office_address") or {}
            incorporated = item.get("date_of_creation")
            codes = list(item.get("sic_codes") or [])

            if fetch_profiles and (not codes or not incorporated):
                profile = client.get_company_profile(number)
                if profile:
                    codes = list(profile.get("sic_codes") or codes)
                    incorporated = profile.get("date_of_creation") or incorporated
                    address = profile.get("registered_office_address") or address

            try:
                p = Prospect(
                    company_number=number,
                    company_name=item.get("company_name", "").strip(),
                    sic_codes=codes,
                    postcode=address.get("postal_code"),
                    incorporated_on=date.fromisoformat(incorporated) if incorporated else None,
                    company_status=item.get("company_status", "active"),
                    sector=sector_for_sic(codes, sectors) or sector_name,
                )
            except Exception as e:
                # One malformed record must not end a run over hundreds.
                log.warning("skipping %s: %s", number, e)
                continue

            p.note_source("company_name", "companies_house")
            p.note_source("sic_codes", "companies_house")
            prospects.append(p)

        log.info("  running total: %d unique", len(prospects))

    return prospects


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 1: collect organisations")
    parser.add_argument("--sectors", help="Comma-separated sector names; defaults to all")
    parser.add_argument("--limit", type=int, default=100, help="Companies per sector")
    parser.add_argument("--config", default=str(PROJECT_ROOT / "config" / "targets.yaml"))
    parser.add_argument("--output", default=str(PROJECT_ROOT / "data" / "raw" / "companies.csv"))
    parser.add_argument("--no-profiles", action="store_true", help="Skip profile lookups")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")

    with open(args.config, encoding="utf-8") as f:
        config = yaml.safe_load(f)
    sector_names = (
        [s.strip() for s in args.sectors.split(",")] if args.sectors else list(config["sectors"])
    )

    client = CompaniesHouseClient(os.environ.get("CH_API_KEY", ""))
    prospects = collect(client, config, sector_names, args.limit, fetch_profiles=not args.no_profiles)

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(to_dataframe_rows(prospects)).to_csv(out_path, index=False)

    log.info("")
    log.info("Collected:     %d organisations", len(prospects))
    log.info("API requests:  %d", client.stats["requests"])
    log.info("Cache hits:    %d", client.stats["cache_hits"])
    log.info("Written to %s", out_path)
    return 0


if __name__ == "__main__":
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass
    raise SystemExit(main())
