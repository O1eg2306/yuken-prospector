"""Stage 4 — prioritisation and rationale.

Weights and sector theses live in targets.yaml rather than in code: the
person operating this system is not a developer. score_breakdown is stored
alongside each record so "why does this company score 65?" is answered by
the data, not by the author's memory.
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import yaml

sys.path.insert(0, str(Path(__file__).parent))
from models import Prospect, from_dataframe_row, to_dataframe_rows  # noqa: E402

log = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).parent.parent

TEAM_SIZE_MIN = 10
TEAM_SIZE_MAX = 250


def compute_score(p: Prospect, config: dict) -> tuple[int, dict[str, int]]:
    rules = config.get("scoring", {})
    sectors = config.get("sectors", {})
    breakdown: dict[str, int] = {}

    if p.website:
        breakdown["has_website"] = rules.get("has_website", 10)

    if p.email and not p.is_personal_email:
        breakdown["has_role_email"] = rules.get("has_role_email", 15)
    elif p.email:
        # A named address is useful but carries a GDPR caveat — half weight.
        breakdown["has_personal_email"] = rules.get("has_role_email", 15) // 2

    if p.hiring_signals:
        breakdown["hiring_now"] = rules.get("hiring_now", 20)
    elif p.has_careers_page:
        breakdown["has_careers_page"] = rules.get("has_careers_page", 5)

    if p.team_size_estimate and TEAM_SIZE_MIN <= p.team_size_estimate <= TEAM_SIZE_MAX:
        breakdown["team_size_in_range"] = rules.get("team_size_in_range", 20)

    if p.incorporated_on:
        years = (date.today() - p.incorporated_on).days / 365.25
        if years >= 3:
            breakdown["established_3plus_years"] = rules.get("incorporated_3plus_years", 10)

    if p.sector and p.sector in sectors:
        breakdown["sector_weight"] = sectors[p.sector].get("weight", 0)

    return sum(breakdown.values()), breakdown


def build_rationale(p: Prospect, config: dict) -> str:
    """Written for the person about to send the email, so it has to read
    like a colleague's note rather than a field dump."""
    sectors = config.get("sectors", {})
    sector_cfg = sectors.get(p.sector or "", {})
    parts: list[str] = []

    label = sector_cfg.get("label", p.sector or "target-list company")
    parts.append(f"{label} (~{p.team_size_estimate} staff)" if p.team_size_estimate else label)

    if p.hiring_signals:
        parts.append(f"hiring in: {', '.join(p.hiring_signals[:2])} — budget and growth signals")
    elif p.has_careers_page:
        parts.append("has a careers page — actively recruiting")

    if thesis := sector_cfg.get("thesis"):
        parts.append(thesis)

    # Caveats the salesperson needs before writing.
    if p.website_confidence == "medium":
        parts.append("website resolved automatically — verify before contact")
    if p.is_personal_email:
        parts.append("named contact — check lawful basis before outreach")
    if not p.email:
        parts.append("no contact found, manual lookup needed")

    return ". ".join(s[0].upper() + s[1:] if s else s for s in parts) + "."


def deduplicate(prospects: list[Prospect]) -> tuple[list[Prospect], int]:
    """Two passes. The second catches groups running several legal entities
    on one website — for outreach that is a single recipient."""
    by_number: dict[str, Prospect] = {}
    for p in prospects:
        by_number.setdefault(p.company_number, p)

    by_domain: dict[str, Prospect] = {}
    no_domain: list[Prospect] = []

    for p in by_number.values():
        d = p.domain
        if not d:
            no_domain.append(p)
            continue
        existing = by_domain.get(d)
        if existing is None or p.score > existing.score:
            by_domain[d] = p

    result = list(by_domain.values()) + no_domain
    return result, len(prospects) - len(result)


def score_all(prospects: list[Prospect], config: dict) -> list[Prospect]:
    for p in prospects:
        p.score, p.score_breakdown = compute_score(p, config)
        p.rationale = build_rationale(p, config)
    return prospects


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 4: prioritisation and rationale")
    parser.add_argument("--input", default=str(PROJECT_ROOT / "data" / "interim" / "enriched.csv"))
    parser.add_argument("--output", default=str(PROJECT_ROOT / "data" / "output" / "prospects.csv"))
    parser.add_argument("--config", default=str(PROJECT_ROOT / "config" / "targets.yaml"))
    parser.add_argument("--min-score", type=int, default=0)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")

    with open(args.config, encoding="utf-8") as f:
        config = yaml.safe_load(f)

    df = pd.read_csv(args.input)
    prospects = [from_dataframe_row(r) for r in df.to_dict("records")]

    prospects = score_all(prospects, config)
    prospects, removed = deduplicate(prospects)
    prospects.sort(key=lambda p: p.score, reverse=True)

    if args.min_score:
        before = len(prospects)
        prospects = [p for p in prospects if p.score >= args.min_score]
        log.info("Dropped below score %d: %d", args.min_score, before - len(prospects))

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(to_dataframe_rows(prospects)).to_csv(out_path, index=False)

    log.info("Duplicates removed: %d", removed)
    log.info("Records:            %d", len(prospects))
    if prospects:
        scores = sorted(p.score for p in prospects)
        log.info("Score: max %d, median %d, min %d", scores[-1], scores[len(scores) // 2], scores[0])
        log.info("")
        for p in prospects[:3]:
            log.info("  %3d  %s", p.score, p.company_name)
            log.info("       %s", p.rationale)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
