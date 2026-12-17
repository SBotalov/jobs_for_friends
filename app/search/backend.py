"""The only module that talks to Meilisearch."""

import asyncio
from typing import Any

import httpx

from app.core.config import settings

INDEX_SETTINGS = {
    "searchableAttributes": ["title", "title_normalized", "company_name", "locations"],
    "filterableAttributes": [
        "seniority", "employment_types", "workplace", "zones", "place_ids", "countries", "company_slug",
        "has_salary", "salary_max_usd_year", "listed_at", "source", "id", "new_at",
    ],
    "sortableAttributes": ["listed_at", "fresh_at", "salary_max_usd_year"],
    "rankingRules": ["sort", "words", "typo", "proximity", "attribute", "quality:desc", "exactness", "listed_at:desc"],
    "faceting": {"maxValuesPerFacet": 300, "sortFacetValuesBy": {"*": "count"}},
    "pagination": {"maxTotalHits": 1000},
    "typoTolerance": {"minWordSizeForTypos": {"oneTypo": 5, "twoTypos": 9}},
    "synonyms": {
        "swe": ["software engineer"], "sde": ["software engineer"], "dev": ["developer"], "sre": ["site reliability engineer"],
        "ml": ["machine learning"], "machine learning": ["ml"], "rn": ["registered nurse"], "hr": ["people", "human resources"],
        "pm": ["product manager", "project manager"], "ae": ["account executive"], "sdr": ["sales development representative"],
        "frontend": ["front end"], "backend": ["back end"], "fullstack": ["full stack"], "ux": ["user experience"],
    },
}  # fmt: skip


class SearchUnavailable(Exception):
    pass


class Meilisearch:
    def __init__(self, index: str | None = None):
        self.index = index or settings().jobs_index
        self._http = httpx.AsyncClient(
            base_url=settings().meili_url, headers={"Authorization": f"Bearer {settings().meili_key}"}, timeout=20
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _call(self, method: str, path: str, body: Any = None) -> Any:
        try:
            r = await self._http.request(method, path, json=body)
            r.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise SearchUnavailable(f"{exc.response.status_code}: {exc.response.text[:300]}") from exc
        except httpx.HTTPError as exc:
            raise SearchUnavailable(f"{type(exc).__name__}: {exc}") from exc
        return r.json()

    async def wait(self, task: dict, seconds: int = 60) -> None:
        for _ in range(seconds * 10):
            t = await self._call("GET", f"/tasks/{task['taskUid']}")
            if t["status"] == "succeeded":
                return
            if t["status"] in ("failed", "canceled"):
                raise SearchUnavailable(f"task {t['uid']} {t['status']}: {t.get('error')}")
            await asyncio.sleep(0.1)
        raise SearchUnavailable(f"task {task['taskUid']} did not finish in time")

    async def configure(self) -> None:
        await self.wait(await self._call("PATCH", f"/indexes/{self.index}/settings", INDEX_SETTINGS), 900)

    async def upsert(self, docs: list[dict]) -> dict:
        return await self._call("POST", f"/indexes/{self.index}/documents?primaryKey=id", docs)

    async def delete(self, ids: list[int]) -> dict:
        return await self._call("POST", f"/indexes/{self.index}/documents/delete-batch", ids)

    async def clear(self) -> None:
        await self.wait(await self._call("DELETE", f"/indexes/{self.index}/documents"))

    async def count(self) -> int:
        return (await self._call("GET", f"/indexes/{self.index}/stats"))["numberOfDocuments"]

    async def multi_search(self, queries: list[dict]) -> list[dict]:
        return (await self._call("POST", "/multi-search", {"queries": [{"indexUid": self.index, **q} for q in queries]}))[
            "results"
        ]
