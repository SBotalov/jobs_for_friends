"""What every adapter must produce (02 §2). There is deliberately no description field (ADR-0015)."""

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, Field, field_validator

MAX_TEXT = 300  # nothing longer than this may reach a SourceJob or a snapshot


class RawLocation(BaseModel):
    text: str  # as the employer wrote it
    fallback: str | None = None  # structured address, used when the text can't be resolved
    country: str | None = None  # ISO-3166 alpha-2 hint from the source
    is_address: bool = False  # city, state and country from separate fields, so it means one place in that country


class RawSalary(BaseModel):
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    period: str  # hour | day | week | month | year
    min_amount: Decimal | None = None
    max_amount: Decimal | None = None
    raw: str | None = None


class SourceJob(BaseModel):
    external_id: str = Field(min_length=1, max_length=100)
    source_url: str = Field(pattern=r"^https://", max_length=2000)
    title: str = Field(min_length=1, max_length=MAX_TEXT)
    locations: list[RawLocation] = []
    employment_type_raw: str | None = None
    workplace_raw: str | None = None
    salary: list[RawSalary] = []
    seniority_raw: str | None = None
    language_raw: str | None = None
    department_raw: str | None = None
    posted_at: datetime | None = None
    source_updated_at: datetime | None = None

    @field_validator("title", mode="before")
    @classmethod
    def _clean_title(cls, v: str) -> str:
        return " ".join(str(v or "").split())


@dataclass
class ParseFailure:
    external_id: str | None
    message: str


@dataclass
class Listing:
    items: list[SourceJob]
    complete: bool  # True only if every open job was enumerated
    failures: list[ParseFailure] = field(default_factory=list)
    company_name: str | None = None
