"""Keeps the search index in step with Postgres through the outbox table (05 §7)."""

import logging

from psycopg_pool import AsyncConnectionPool

from app.search.backend import Meilisearch
from app.search.documents import build

log = logging.getLogger(__name__)
BATCH = 1000


async def drain(pool: AsyncConnectionPool, search: Meilisearch) -> int:
    """Sends queued changes. If Meilisearch fails, the transaction rolls back and the queue stays as it was."""
    total = 0
    while True:
        async with pool.connection() as conn:
            rows = await (await conn.execute(
                # A list, not IN (SELECT ...): the database may choose the batch again for every row in the queue when it
                # expects a short one, as it does after the queue was empty for a while.
                """DELETE FROM search_outbox WHERE id = ANY(ARRAY(
                     SELECT id FROM search_outbox ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED)) RETURNING entity_id""", (BATCH,)
            )).fetchall()  # fmt: skip
            if not rows:
                return total
            ids = list({r["entity_id"] for r in rows})
            docs = await build(conn, ids)
            gone = sorted(set(ids) - {d["id"] for d in docs})
            if docs:
                await search.wait(await search.upsert(docs))
            if gone:
                await search.wait(await search.delete(gone))
            total += len(ids)


async def rebuild(pool: AsyncConnectionPool, search: Meilisearch) -> int:
    """Empties the index and fills it again from Postgres. Use after changing the document or index settings."""
    await search.configure()
    await search.clear()
    async with pool.connection() as conn:
        await conn.execute("DELETE FROM search_outbox")
        await conn.execute("INSERT INTO search_outbox (index_name, entity_id, op) SELECT 'jobs', id, 'upsert' FROM dedup_cluster")
    return await drain(pool, search)
