"""Shared data model passed between pipeline stages."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

# Records keep their status instead of being dropped: a company that
# couldn't be enriched is still a valid target, just an incomplete one.
ProspectStatus = Literal["ok", "no_website", "scrape_failed", "robots_denied"]
Confidence = Literal["high", "medium", "low"]


class Prospect(BaseModel):
    # Companies House
    company_number: str
    company_name: str
    sic_codes: list[str] = Field(default_factory=list)
    postcode: str | None = None
    incorporated_on: date | None = None
    company_status: str = "active"
    sector: str | None = None

    # Enrichment
    website: str | None = None
    website_confidence: Confidence | None = None
    email: str | None = None
    is_personal_email: bool = False
    phone: str | None = None
    linkedin_url: str | None = None
    team_size_estimate: int | None = None
    has_careers_page: bool = False
    hiring_signals: list[str] = Field(default_factory=list)

    # Scoring
    score: int = 0
    score_breakdown: dict[str, int] = Field(default_factory=dict)
    rationale: str = ""

    # Provenance
    sources: dict[str, str] = Field(default_factory=dict)
    collected_at: datetime = Field(default_factory=datetime.now)
    status: ProspectStatus = "ok"
    skip_reason: str | None = None

    @field_validator("company_number", mode="before")
    @classmethod
    def _normalise_company_number(cls, v) -> str:
        """
        Company numbers are 8 characters, zero-padded. pandas reads a column
        of all-numeric values as int64 and silently drops leading zeros, which
        breaks deduplication. mode="before" is required: without it pydantic
        rejects the int64 before this runs.
        """
        v = str(v).strip().upper()
        return v.zfill(8) if v.isdigit() else v

    @field_validator("postcode")
    @classmethod
    def _normalise_postcode(cls, v: str | None) -> str | None:
        return v.strip().upper() if v else None

    def note_source(self, field: str, source: str) -> None:
        self.sources[field] = source

    @property
    def domain(self) -> str | None:
        """Bare domain, used as the secondary deduplication key."""
        if not self.website:
            return None
        d = self.website.lower()
        for prefix in ("https://", "http://"):
            d = d.removeprefix(prefix)
        return d.removeprefix("www.").split("/")[0].strip() or None


def to_dataframe_rows(prospects: list[Prospect]) -> list[dict]:
    """Flatten to CSV-safe dicts. Lists and dicts are joined with '|' so they
    survive a round-trip; a raw Python list would be written as its repr."""
    rows = []
    for p in prospects:
        row = p.model_dump(mode="json")
        row["sic_codes"] = "|".join(p.sic_codes)
        row["hiring_signals"] = "|".join(p.hiring_signals)
        row["score_breakdown"] = "|".join(f"{k}={v}" for k, v in p.score_breakdown.items())
        row["sources"] = "|".join(f"{k}={v}" for k, v in p.sources.items())
        rows.append(row)
    return rows


def from_dataframe_row(row: dict) -> Prospect:
    def split_list(value) -> list[str]:
        if not value or str(value) == "nan":
            return []
        return [x for x in str(value).split("|") if x]

    def split_dict(value) -> dict:
        out = {}
        for pair in split_list(value):
            if "=" in pair:
                k, _, v = pair.partition("=")
                out[k] = v
        return out

    data = dict(row)
    data["sic_codes"] = split_list(data.get("sic_codes"))
    data["hiring_signals"] = split_list(data.get("hiring_signals"))
    data["sources"] = split_dict(data.get("sources"))
    breakdown = split_dict(data.get("score_breakdown"))
    data["score_breakdown"] = {k: int(v) for k, v in breakdown.items() if str(v).lstrip("-").isdigit()}

    # pandas hands back NaN for empty cells and numpy scalars for numbers;
    # pydantic accepts neither.
    cleaned: dict = {}
    for key, value in data.items():
        if hasattr(value, "item"):
            value = value.item()
        if value is None or (isinstance(value, float) and value != value) or str(value) == "nan":
            value = None
        cleaned[key] = value

    # An empty string round-trips as NaN -> None, which is invalid for a
    # non-optional field. Dropping the key lets the default apply instead.
    for key in [k for k, v in cleaned.items() if v is None]:
        field = Prospect.model_fields.get(key)
        if field is None:
            cleaned.pop(key)
            continue
        has_default = field.default is not None and repr(field.default) != "PydanticUndefined"
        if field.default_factory is not None or has_default:
            cleaned.pop(key)

    return Prospect(**cleaned)
