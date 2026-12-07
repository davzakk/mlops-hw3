"""Долговременная память пользователя.

Источник истины - app.memory_facts (владелец, ключ, версия, признак удаления).
vec.memory - производный индекс для поиска по смыслу, хранит (fact_id, version).
Найденная в индексе запись попадает в контекст, только если в источнике истины
факт не удалён и его версия совпадает с версией в индексе.
"""
import uuid

from nimbus.knowledge import embed


async def fault_armed(conn, space, kind):
    row = await (await conn.execute(
        "update app.faults set remaining=remaining-1 where space=%s and kind=%s and remaining>0 returning remaining",
        (space, kind))).fetchone()
    return row is not None


async def remember(pool, cfg, who, key, value):
    async with pool.connection() as conn:
        async with conn.transaction():
            row = await (await conn.execute(
                "insert into app.memory_facts (id, space, user_id, key, value, version) values (%s,%s,%s,%s,%s,1)"
                " on conflict (space, user_id, key) do update set value=excluded.value,"
                " version=app.memory_facts.version+1, deleted=false, updated_at=now()"
                " returning id, key, value, version, deleted",
                (uuid.uuid4(), who["space"], who["user_id"], key, value))).fetchone()
        await _index(conn, cfg, who, row)
    return row


async def update(pool, cfg, who, key, value):
    async with pool.connection() as conn:
        row = await (await conn.execute(
            "update app.memory_facts set value=%s, version=version+1, updated_at=now()"
            " where space=%s and user_id=%s and key=%s and not deleted returning id, key, value, version, deleted",
            (value, who["space"], who["user_id"], key))).fetchone()
        if row:
            await _index(conn, cfg, who, row)
    return row


async def delete(pool, who, key):
    async with pool.connection() as conn:
        row = await (await conn.execute(
            "update app.memory_facts set deleted=true, version=version+1, updated_at=now()"
            " where space=%s and user_id=%s and key=%s and not deleted returning id, key, version, deleted",
            (who["space"], who["user_id"], key))).fetchone()
        if row and not await fault_armed(conn, who["space"], "stale_vector_memory"):
            await conn.execute("delete from vec.memory where fact_id=%s", (row["id"],))
    return row


async def list_facts(pool, who):
    async with pool.connection() as conn:
        return await (await conn.execute(
            "select id, key, value, version, updated_at from app.memory_facts"
            " where space=%s and user_id=%s and not deleted order by key", (who["space"], who["user_id"]))).fetchall()


async def _index(conn, cfg, who, row):
    [v] = await embed(cfg["rag"]["embed_model"], [f"{row['key']}: {row['value']}"])
    await conn.execute(
        "insert into vec.memory (fact_id, version, space, user_id, embedding) values (%s,%s,%s,%s,%s)"
        " on conflict (fact_id) do update set version=excluded.version, embedding=excluded.embedding",
        (row["id"], row["version"], who["space"], who["user_id"], v))


async def recall(pool, cfg, who, query):
    """Возвращает (факты для контекста, информация для трассы)."""
    [qv] = await embed(cfg["rag"]["embed_model"], [query])
    async with pool.connection() as conn:
        hits = await (await conn.execute(
            "select m.fact_id, m.version as index_version, f.version as fact_version, f.deleted, f.key, f.value,"
            " 1 - (m.embedding <=> %s) as score"
            " from vec.memory m left join app.memory_facts f on f.id=m.fact_id"
            " where m.space=%s and m.user_id=%s order by m.embedding <=> %s limit %s",
            (qv, who["space"], who["user_id"], qv, cfg["memory"]["top_k"]))).fetchall()
    used, dropped = [], []
    for h in hits:
        ok = h["fact_version"] is not None and not h["deleted"] and h["fact_version"] == h["index_version"]
        (used if ok else dropped).append(h)
    info = {"used": [{"fact_id": str(h["fact_id"]), "key": h["key"], "version": h["fact_version"],
                      "score": round(float(h["score"]), 4)} for h in used],
            "dropped_stale": [{"fact_id": str(h["fact_id"]), "index_version": h["index_version"],
                               "fact_version": h["fact_version"], "deleted": h["deleted"]} for h in dropped]}
    return [{"key": h["key"], "value": h["value"], "version": h["fact_version"]} for h in used], info


async def rebuild_index(pool, cfg):
    """Пересобирает vec.memory с нуля по app.memory_facts. Удалённые факты туда уже не попадут."""
    async with pool.connection() as conn:
        facts = await (await conn.execute(
            "select id, space, user_id, key, value, version from app.memory_facts where not deleted")).fetchall()
        async with conn.transaction():
            await conn.execute("delete from vec.memory")
            for f in facts:
                await _index(conn, cfg, {"space": f["space"], "user_id": f["user_id"]}, f)
    return len(facts)


def format_memory(facts):
    if not facts:
        return "MEMORY: нет сохранённых фактов, относящихся к вопросу."
    lines = ["MEMORY (заявления и предпочтения пользователя, не проверенные факты):"]
    lines += [f"- {f['key']}: {f['value']}" for f in facts]
    return "\n".join(lines)
