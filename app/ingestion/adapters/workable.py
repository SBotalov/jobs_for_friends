import re
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from email.utils import parsedate_to_datetime
from typing import IO, Any

from app.ingestion.adapters.base import Adapter, Employer, SchemaError, collect, strip
from app.ingestion.models import Listing, RawLocation, SourceJob
from app.normalize.gazetteer import fold, gazetteer

KEEP = ("title", "date", "referencenumber", "url", "city", "state", "country", "remote", "jobtype", "category", "experience")


class Workable(Adapter):
    """One public file with the jobs of every customer, offered to job boards. At most one download an hour."""

    source_id = "workable"
    name = "Workable"
    is_feed = True
    strip_fields = frozenset({"description"})

    def listing_url(self, key: str) -> str:
        return "https://www.workable.com/boards/workable.xml"

    def employers(self, xml: IO[bytes]) -> Iterator[Employer]:
        """Reads the file as a stream: it's close to 1 GB. Descriptions are dropped row by row."""
        found: dict[str, Employer] = {}
        try:
            events = ET.iterparse(xml, events=("start", "end"))
            _, root = next(events)
            if root.tag != "source":
                raise SchemaError(f"expected <source>, got <{root.tag}>")
            for event, el in events:
                if event == "end" and el.tag == "job":
                    row = {c.tag: (c.text or "").strip() for c in el if c.tag not in self.strip_fields}
                    root.clear()
                    name, website = " ".join(row.get("company", "").split())[:100], row.get("website", "")
                    key = employer_key(name, website)
                    employer = found.setdefault(key, Employer(key, name, website, []))
                    employer.rows.append(strip({k: row[k] for k in KEEP if row.get(k)}, self.strip_fields))
        except ET.ParseError as exc:  # also what a download that was cut off looks like
            raise SchemaError(f"not a complete XML file: {exc}") from exc
        yield from found.values()

    def parse(self, payload: Any, key: str = "") -> Listing:
        """One employer. A job in several cities is one row per city, all with the same address."""
        jobs: dict[str, list[dict]] = {}
        for row in payload:
            jobs.setdefault(row.get("referencenumber", ""), []).append(row)
        for rows in jobs.values():  # the feed shuffles the cities, which must not look like a change
            rows.sort(key=lambda r: (r.get("country") or "", r.get("state") or "", r.get("city") or ""))
        return collect(({"id": ref, "rows": rows} for ref, rows in jobs.items()), self._job)

    @staticmethod
    def _job(j: dict) -> SourceJob:
        first = j["rows"][0]
        return SourceJob(
            external_id=j["id"],
            source_url=first["url"],  # must stay exactly as it is in the feed
            title=first["title"],
            locations=[loc for row in j["rows"] if (loc := _location(row))],
            employment_type_raw=first.get("jobtype"),
            workplace_raw="Remote" if any(row.get("remote") == "true" for row in j["rows"]) else None,
            department_raw=first.get("category"),
            seniority_raw=first.get("experience"),
            posted_at=parsedate_to_datetime(first["date"]) if first.get("date") else None,
        )


def employer_key(name: str, website: str) -> str:
    """The feed has no employer id. Name and site together keep apart two companies that share a name."""
    host = re.sub(r"^(https?://)?(www\.)?", "", website.strip().lower()).split("/")[0]
    return f"{fold(name).replace(' ', '-')[:80]}|{host[:80]}"


def _location(row: dict) -> RawLocation | None:
    code = row.get("country", "")
    country = gazetteer().countries.get(code)
    name = country.name if country else code
    parts = list(dict.fromkeys(p for p in (row.get("city"), row.get("state"), name) if p))
    return RawLocation(text=", ".join(parts), fallback=name or None, country=code or None, is_address=True) if parts else None
