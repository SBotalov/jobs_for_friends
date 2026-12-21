import re
from typing import Any
from urllib.parse import quote

from app.ingestion.adapters.base import Adapter, SchemaError, collect
from app.ingestion.models import Listing, RawLocation, RawSalary, SourceJob

INTERVAL = re.compile(r"^1 (HOUR|DAY|WEEK|MONTH|YEAR)$")


class Ashby(Adapter):
    """Documented posting API. It always sends descriptions; they are deleted on arrival."""

    source_id = "ashby"
    name = "Ashby"
    strip_fields = frozenset({"descriptionHtml", "descriptionPlain", "additionalInformation"})

    def listing_url(self, key: str) -> str:
        return f"https://api.ashbyhq.com/posting-api/job-board/{key}?includeCompensation=true"

    def board_page(self, key: str) -> str:
        return f"https://jobs.ashbyhq.com/{key}"

    def fallback_link(self, key: str) -> str | None:
        """The job view that Ashby's embed script loads into a company's own careers page. It still opens when the company
        has switched off its pages on jobs.ashbyhq.com, and a wrong id gives 404 there."""
        return f"https://jobs.ashbyhq.com/{quote(key, safe='')}/{{id}}?embed=js"

    def parse(self, payload: Any, key: str = "") -> Listing:
        if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
            raise SchemaError("expected an object with a 'jobs' list")
        return collect(payload["jobs"], self._job)

    @staticmethod
    def _job(j: dict) -> SourceJob | None:
        if j.get("isListed") is False:
            return None
        locations = [_location(j.get("location"), j.get("address"))]
        locations += [_location(s.get("location"), s.get("address")) for s in j.get("secondaryLocations") or []]
        return SourceJob(
            external_id=j["id"],
            source_url=j["jobUrl"],
            title=j["title"],
            locations=[loc for loc in locations if loc],
            employment_type_raw=j.get("employmentType"),
            workplace_raw=j.get("workplaceType") or ("Remote" if j.get("isRemote") else None),
            department_raw=j.get("department") or j.get("team"),
            salary=_salary(j) if j.get("shouldDisplayCompensationOnJobPostings") else [],
            posted_at=j.get("publishedAt"),
        )


def _location(text: str | None, address: dict | None) -> RawLocation | None:
    postal = (address or {}).get("postalAddress") or {}
    parts = [postal.get(k) for k in ("addressLocality", "addressRegion", "addressCountry")]
    fallback = ", ".join(dict.fromkeys(p.strip() for p in parts if p and p.strip()))
    text = (text or "").strip() or fallback
    return RawLocation(text=text, fallback=fallback or None) if text else None


def _salary(j: dict) -> list[RawSalary]:
    """One entry per distinct base salary range. Equity, bonus and commission are left out."""
    out: dict[tuple, RawSalary] = {}
    for tier in (j.get("compensation") or {}).get("compensationTiers") or []:
        for c in tier.get("components") or []:
            interval = INTERVAL.match(c.get("interval") or "")
            low, high = c.get("minValue"), c.get("maxValue")
            # "OTE" ranges include commission, so they aren't base pay
            if c.get("compensationType") != "Salary" or not interval or not (low or high) \
                    or not c.get("currencyCode") or "OTE" in (c.get("summary") or ""):  # fmt: skip
                continue
            key = (c["currencyCode"], interval[1], low, high)
            out.setdefault(key, RawSalary(currency=c["currencyCode"], period=interval[1].lower(),
                                          min_amount=low or None, max_amount=high or None, raw=c.get("summary")))  # fmt: skip
    return list(out.values())
