from typing import Any
from urllib.parse import quote

from app.ingestion.adapters.base import Adapter, SchemaError, collect
from app.ingestion.models import Listing, RawLocation, SourceJob


class Greenhouse(Adapter):
    """Documented job-board API. Called without content=true, so no descriptions are sent."""

    source_id = "greenhouse"
    name = "Greenhouse"
    strip_fields = frozenset({"content", "metadata", "data_compliance", "questions"})

    def listing_url(self, key: str) -> str:
        return f"https://boards-api.greenhouse.io/v1/boards/{key}/jobs"

    def board_page(self, key: str) -> str:
        return f"https://boards-api.greenhouse.io/v1/boards/{key}"

    def fallback_link(self, key: str) -> str | None:
        """Greenhouse's own application form, which shows the job too. Many companies link their jobs to their own site, and
        some of those pages are gone. On boards.greenhouse.io robots.txt forbids /embed/, on job-boards.greenhouse.io it doesn't."""
        return f"https://job-boards.greenhouse.io/embed/job_app?for={quote(key, safe='')}&token={{id}}"

    def parse(self, payload: Any, key: str = "") -> Listing:
        if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
            raise SchemaError("expected an object with a 'jobs' list")
        listing = collect(payload["jobs"], self._job)
        total = (payload.get("meta") or {}).get("total")
        if total is not None and total != len(payload["jobs"]):
            listing.complete = False
        listing.company_name = next((n for j in payload["jobs"] if (n := (j.get("company_name") or "").strip())), None)
        return listing

    @staticmethod
    def _job(j: dict) -> SourceJob:
        location = ((j.get("location") or {}).get("name") or "").strip()
        return SourceJob(
            external_id=str(j["id"]),
            source_url=j["absolute_url"].replace("http://", "https://", 1),
            title=j["title"],
            locations=[RawLocation(text=location)] if location else [],
            language_raw=j.get("language"),
            posted_at=j.get("first_published"),
            source_updated_at=j.get("updated_at"),
        )
