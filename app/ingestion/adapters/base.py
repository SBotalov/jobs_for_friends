from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import IO, Any, ClassVar

from pydantic import ValidationError

from app.ingestion.models import MAX_TEXT, Listing, ParseFailure, SourceJob


class SchemaError(Exception):
    """The response doesn't have the shape we know. The run fails and expires nothing."""


@dataclass
class Employer:
    """One company's part of a feed."""

    key: str
    name: str
    website: str
    rows: list[dict]


def strip(value: Any, drop: frozenset[str]) -> Any:
    """Delete description and contact fields, and any other long text, before anything is kept."""
    if isinstance(value, dict):
        return {k: strip(v, drop) for k, v in value.items() if k not in drop}
    if isinstance(value, list):
        return [strip(v, drop) for v in value]
    if isinstance(value, str) and len(value) > MAX_TEXT and not value.startswith("https://"):
        return None
    return value


class Adapter:
    """One per source, no per-company code. Adapters are pure: they do no I/O and never touch the database."""

    source_id: ClassVar[str]
    name: ClassVar[str]
    strip_fields: ClassVar[frozenset[str]] = frozenset()
    is_feed: ClassVar[bool] = False  # one download with the jobs of many employers (feed.py)
    legal_tier: ClassVar[str] = "t0_documented"
    delay_ms: ClassVar[int] = 1000  # between two requests to one site
    redirect_is_gone: ClassVar[bool] = False  # it answers with a redirect where others say 404
    checks_job_pages: ClassVar[bool] = True  # open a new board's first job pages, to see if the links work

    def listing_url(self, key: str) -> str:
        raise NotImplementedError

    def board_page(self, key: str) -> str:
        """Public page whose <title> holds the company's name, for lists that don't include it."""
        raise NotImplementedError

    def name_page(self, key: str, listing: Listing) -> str | None:
        """Where to read the company's name at the first check. None: it can't be told yet, so ask again next time."""
        return self.board_page(key)

    def fallback_link(self, key: str) -> str | None:
        """Where a job can be opened when the link the list gives doesn't work: a pattern with {id} (see crawl.with_job_links)."""
        return None

    def parse(self, payload: Any, key: str = "") -> Listing:
        """`key` is the board's name, for lists that leave out the jobs' addresses."""
        raise NotImplementedError

    def employers(self, xml: IO[bytes]) -> Iterator[Employer]:
        """Feeds only. `parse` then takes the rows of one employer."""
        raise NotImplementedError

    def strip(self, payload: Any) -> Any:
        return strip(payload, self.strip_fields)


def collect(rows: Iterable[dict], build: Callable[[dict], SourceJob | None]) -> Listing:
    """Build every job; a malformed one is reported and skipped, and the rest still count.

    A skipped job makes the listing incomplete, so it can't be mistaken for a closed job.
    """
    items: dict[str, SourceJob] = {}
    failures: list[ParseFailure] = []
    for row in rows:
        try:
            job = build(row)
        except (ValidationError, KeyError, TypeError, ValueError, AttributeError) as exc:
            ext = row.get("id") if isinstance(row, dict) else None
            failures.append(ParseFailure(str(ext) if ext else None, f"{type(exc).__name__}: {exc}"[:500]))
            continue
        if job is not None:
            items.setdefault(job.external_id, job)
    return Listing(list(items.values()), complete=not failures, failures=failures)
