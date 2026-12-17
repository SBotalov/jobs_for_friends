from typing import Any

from app.ingestion.adapters.base import Adapter, SchemaError, collect
from app.ingestion.models import Listing, RawLocation, SourceJob

# Compared with 996 job titles on 2026-12-17: titles that say remote, hybrid or on-site agree with these.
WORKPLACE = {"0": "On-site", "1": "Remote", "2": "Hybrid"}


class BambooHR(Adapter):
    """The list behind a company's public careers page. It isn't documented, and BambooHR's terms don't say whether
    visitors may read it with a program. So all companies together share one slow pace (http.VENDORS), and
    `aggctl source bamboohr off` stops everything.

    It has no posting dates and no ETag: every check gets the whole list, a few KB."""

    source_id = "bamboohr"
    name = "BambooHR"
    legal_tier = "t2_undocumented"
    delay_ms = 2000
    redirect_is_gone = True  # an unknown company leads to bamboohr.com, a closed job to the careers page
    checks_names = True
    checks_job_pages = False  # they are on the same site as the list

    def listing_url(self, key: str) -> str:
        return f"https://{key}.bamboohr.com/careers/list"

    def board_page(self, key: str) -> str:
        return f"https://{key}.bamboohr.com/careers/company-info"

    def parse(self, payload: Any, key: str = "") -> Listing:
        if not isinstance(payload, dict) or not isinstance(payload.get("result"), list):
            raise SchemaError("expected an object with a 'result' list")
        listing = collect(payload["result"], lambda j: _job(j, key))
        total = (payload.get("meta") or {}).get("totalCount")
        if total is not None and total != len(payload["result"]):
            listing.complete = False
        return listing


def _job(j: dict, key: str) -> SourceJob:
    location = _location(j.get("location")) or _location(j.get("atsLocation"))  # remote jobs use the second one
    return SourceJob(
        external_id=j["id"],
        source_url=f"https://{key}.bamboohr.com/careers/{j['id']}",
        title=j["jobOpeningName"],
        locations=[location] if location else [],
        employment_type_raw=j.get("employmentStatusLabel"),
        workplace_raw=WORKPLACE.get(j.get("locationType")),
        department_raw=j.get("departmentLabel"),
    )


def _location(place: dict | None) -> RawLocation | None:
    place = place or {}
    country = (place.get("country") or "").strip()
    parts = [(place.get(k) or "").strip() for k in ("city", "state", "province")] + [country]
    parts = list(dict.fromkeys(p for p in parts if p))
    return RawLocation(text=", ".join(parts), fallback=country or None, is_address=True) if parts else None
