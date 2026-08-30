"""Tests for pure functions: scoring, rationale, deduplication, normalisation.

Network calls aren't mocked. On a short build, manually validating real
output found more genuine problems than a mock would have. Scoring is
where a bug is silent — a wrong weight doesn't raise, it just reorders
the list in a way no one can spot by eye.

    pytest tests/ -v
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from models import Prospect  # noqa: E402
from score import build_rationale, compute_score, deduplicate  # noqa: E402

CONFIG_PATH = Path(__file__).parent.parent / "config" / "targets.yaml"


@pytest.fixture
def config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def make_prospect(**kwargs) -> Prospect:
    defaults = {
        "company_number": "12345678",
        "company_name": "Test Ltd",
        "sic_codes": ["78109"],
        "sector": "recruitment",
        "incorporated_on": date(2015, 1, 1),
    }
    return Prospect(**{**defaults, **kwargs})


# --- scoring ---

def test_empty_prospect_scores_only_sector_and_age(config):
    score, breakdown = compute_score(make_prospect(), config)
    assert breakdown == {"established_3plus_years": 10, "sector_weight": 20}
    assert score == 30


def test_role_email_scores_higher_than_personal(config):
    role = make_prospect(website="https://a.com", email="hello@a.com", is_personal_email=False)
    personal = make_prospect(website="https://a.com", email="j.smith@a.com", is_personal_email=True)
    assert compute_score(role, config)[0] > compute_score(personal, config)[0]


def test_hiring_signals_beat_bare_careers_page(config):
    a, ba = compute_score(make_prospect(has_careers_page=True, hiring_signals=["ai"]), config)
    b, bb = compute_score(make_prospect(has_careers_page=True), config)
    assert "hiring_now" in ba and "hiring_now" not in bb
    assert a > b


@pytest.mark.parametrize("size,expected", [(5, False), (10, True), (100, True), (250, True), (400, False)])
def test_team_size_window(config, size, expected):
    """Boundaries included — this is where off-by-one bugs live."""
    _, breakdown = compute_score(make_prospect(team_size_estimate=size), config)
    assert ("team_size_in_range" in breakdown) is expected


def test_young_company_gets_no_age_bonus(config):
    _, breakdown = compute_score(make_prospect(incorporated_on=date.today()), config)
    assert "established_3plus_years" not in breakdown


def test_breakdown_sums_to_score(config):
    """The breakdown exists to explain the total — if it doesn't add up,
    the explanation is lying."""
    p = make_prospect(website="https://a.com", email="hello@a.com",
                      team_size_estimate=40, hiring_signals=["ai"])
    score, breakdown = compute_score(p, config)
    assert sum(breakdown.values()) == score


def test_unknown_sector_does_not_crash(config):
    score, breakdown = compute_score(make_prospect(sector="nonexistent"), config)
    assert "sector_weight" not in breakdown
    assert score >= 0


# --- rationale ---

def test_rationale_is_human_readable(config):
    text = build_rationale(make_prospect(team_size_estimate=40, hiring_signals=["ai"]), config).lower()
    assert "recruitment agency" in text
    assert "40" in text
    assert "score" not in text


def test_rationale_warns_about_medium_confidence(config):
    p = make_prospect(website="https://a.com", website_confidence="medium")
    assert "verify" in build_rationale(p, config).lower()


def test_rationale_flags_personal_email(config):
    p = make_prospect(email="j.smith@a.com", is_personal_email=True)
    assert "named contact" in build_rationale(p, config).lower()


def test_rationale_notes_missing_contact(config):
    assert "no contact found" in build_rationale(make_prospect(), config).lower()


# --- deduplication ---

def test_dedup_by_company_number():
    result, removed = deduplicate([make_prospect(company_number="12345678") for _ in range(3)])
    assert len(result) == 1
    assert removed == 2


def test_dedup_by_domain_keeps_highest_score():
    a = make_prospect(company_number="11111111", website="https://acme.co.uk", score=30)
    b = make_prospect(company_number="22222222", website="https://www.acme.co.uk", score=70)
    result, removed = deduplicate([a, b])
    assert len(result) == 1
    assert result[0].score == 70
    assert removed == 1


def test_records_without_domain_are_never_dropped():
    items = [make_prospect(company_number=f"1111111{i}") for i in range(4)]
    assert len(deduplicate(items)[0]) == 4


def test_company_number_leading_zeros_preserved():
    """Regression: pandas reads an all-numeric column as int64 and drops
    leading zeros, breaking the deduplication key."""
    assert make_prospect(company_number="123456").company_number == "00123456"
    assert make_prospect(company_number=" 00123456 ").company_number == "00123456"


def test_domain_normalisation():
    assert make_prospect(website="https://www.Acme.co.uk/about").domain == "acme.co.uk"
