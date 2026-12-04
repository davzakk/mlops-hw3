from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pgvector.psycopg import register_vector_async

from nimbus.config import ROOT, database_url


async def _configure(conn):
    await register_vector_async(conn)


async def open_pool(min_size=2, max_size=20):
    import psycopg
    async with await psycopg.AsyncConnection.connect(database_url(), autocommit=True) as conn:
        await conn.execute("create extension if not exists vector")
    pool = AsyncConnectionPool(database_url(), min_size=min_size, max_size=max_size, open=False,
                               kwargs={"row_factory": dict_row, "autocommit": True}, configure=_configure)
    await pool.open(wait=True, timeout=10)
    return pool


async def apply_schema(pool):
    sql = (ROOT / "sql" / "schema.sql").read_text(encoding="utf-8")
    async with pool.connection() as conn:
        await conn.execute("select pg_advisory_lock(4242)")
        try:
            await conn.execute(sql)
        finally:
            await conn.execute("select pg_advisory_unlock(4242)")
