"""Pipeline orchestrator.

Each stage reads a CSV and writes a CSV. That is deliberate: intermediate
files can be opened and inspected, any stage can be re-run on its own, and
a failure late in the run doesn't force re-spending API quota on stage 1.

    python src/run_pipeline.py --sectors recruitment --limit 100
    python src/run_pipeline.py --only enrich
    python src/run_pipeline.py --from-stage score
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from pathlib import Path

import pandas as pd
import yaml

sys.path.insert(0, str(Path(__file__).parent))

from companies_house import CompaniesHouseClient, collect  # noqa: E402
from domain_resolver import DomainResolver, resolve_all  # noqa: E402
from enrich import SiteScraper, enrich_one  # noqa: E402
from models import from_dataframe_row, to_dataframe_rows  # noqa: E402
from score import deduplicate, score_all  # noqa: E402

log = logging.getLogger("pipeline")
PROJECT_ROOT = Path(__file__).parent.parent

STAGES = ["collect", "domains", "enrich", "score"]

PATHS = {
    "raw": PROJECT_ROOT / "data" / "raw" / "companies.csv",
    "domains": PROJECT_ROOT / "data" / "interim" / "with_domains.csv",
    "enriched": PROJECT_ROOT / "data" / "interim" / "enriched.csv",
    "output": PROJECT_ROOT / "data" / "output" / "prospects.csv",
}


def write(prospects, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(to_dataframe_rows(prospects)).to_csv(path, index=False)


def read(path: Path):
    if not path.exists():
        raise SystemExit(
            f"Missing {path}.\nThe previous stage hasn't run — try without --from-stage."
        )
    return [from_dataframe_row(r) for r in pd.read_csv(path).to_dict("records")]


def main() -> int:
    parser = argparse.ArgumentParser(description="YUKEN Prospector pipeline")
    parser.add_argument("--sectors", help="Comma-separated sector names; defaults to all")
    parser.add_argument("--limit", type=int, default=100, help="Companies per sector")
    parser.add_argument("--config", default=str(PROJECT_ROOT / "config" / "targets.yaml"))
    parser.add_argument("--only", choices=STAGES)
    parser.add_argument("--from-stage", choices=STAGES)
    parser.add_argument("--no-search", action="store_true", help="Domain level 1 only")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")

    if args.only:
        stages = [args.only]
    elif args.from_stage:
        stages = STAGES[STAGES.index(args.from_stage):]
    else:
        stages = list(STAGES)

    with open(args.config, encoding="utf-8") as f:
        config = yaml.safe_load(f)

    started = time.monotonic()
    log.info("Stages: %s", " -> ".join(stages))
    log.info("")

    if "collect" in stages:
        log.info("[1/4] Companies House")
        client = CompaniesHouseClient(os.environ.get("CH_API_KEY", ""))
        sector_names = (
            [s.strip() for s in args.sectors.split(",")] if args.sectors else list(config["sectors"])
        )
        prospects = collect(client, config, sector_names, args.limit)
        write(prospects, PATHS["raw"])
        log.info("  -> %d organisations, %d API requests", len(prospects), client.stats["requests"])
        log.info("")

    if "domains" in stages:
        log.info("[2/4] Domain resolution")
        prospects = read(PATHS["raw"])
        resolver = DomainResolver(use_search=not args.no_search)
        prospects = resolve_all(prospects, resolver)
        write(prospects, PATHS["domains"])
        s = resolver.stats
        log.info("  -> high: %d, medium: %d, not found: %d, cached: %d",
                 s["level1"], s["level2"], s["not_found"], s["cache_hits"])
        log.info("")

    if "enrich" in stages:
        log.info("[3/4] Website enrichment")
        prospects = read(PATHS["domains"])
        scraper = SiteScraper()
        for i, p in enumerate(prospects, 1):
            enrich_one(p, scraper)
            if i % 25 == 0:
                log.info("  %d/%d", i, len(prospects))
        write(prospects, PATHS["enriched"])
        log.info("  -> crawled %d, robots denied %d, failed %d",
                 scraper.stats["ok"], scraper.stats["robots_denied"], scraper.stats["failed"])
        log.info("")

    if "score" in stages:
        log.info("[4/4] Prioritisation")
        prospects = read(PATHS["enriched"])
        prospects = score_all(prospects, config)
        prospects, removed = deduplicate(prospects)
        prospects.sort(key=lambda p: p.score, reverse=True)
        write(prospects, PATHS["output"])
        log.info("  -> %d records, %d duplicates removed", len(prospects), removed)
        log.info("")

    elapsed = time.monotonic() - started
    log.info("=" * 52)
    log.info("Done in %dm %ds", int(elapsed // 60), int(elapsed % 60))

    if PATHS["output"].exists():
        df = pd.read_csv(PATHS["output"])
        log.info("")
        log.info("FIGURES FOR README:")
        log.info("  Organisations:   %d", len(df))
        log.info("  Website found:   %d", df["website"].notna().sum())
        log.info("  Contact found:   %d", df["email"].notna().sum())
        if "score" in df:
            log.info("  Mean score:      %.1f", df["score"].mean())
    return 0


if __name__ == "__main__":
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass

    try:
        raise SystemExit(main())
    except ValueError as e:
        # Configuration errors go to the user as a message, not a traceback.
        print(f"\nConfiguration error:\n  {e}\n", file=sys.stderr)
        raise SystemExit(2)
    except KeyboardInterrupt:
        print("\nInterrupted. Intermediate CSVs are saved — resume with --from-stage.",
              file=sys.stderr)
        raise SystemExit(130)
