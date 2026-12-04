"""make seed: загрузка выданных данных. Повторный запуск не плодит дубликаты и не трогает новые обращения."""
import argparse
import asyncio
import json

from nimbus.config import ROOT, load_config
from nimbus.db import apply_schema, open_pool
from nimbus.knowledge import index_documents


def read_jsonl(path):
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


async def seed_domain(pool, state):
    async with pool.connection() as conn:
        async with conn.transaction():
            for i in state["identities"]:
                await conn.execute("insert into nimbus.identities values (%s,%s,%s) on conflict (user_id) do update"
                                   " set tenant_id=excluded.tenant_id, role=excluded.role",
                                   (i["user_id"], i["tenant_id"], i["role"]))
            for a in state["accounts"]:
                await conn.execute("insert into nimbus.accounts values (%s,%s,%s,%s,%s,%s) on conflict (tenant_id) do update"
                                   " set name=excluded.name, plan=excluded.plan, region=excluded.region,"
                                   " storage_used_gib=excluded.storage_used_gib, storage_limit_gib=excluded.storage_limit_gib",
                                   (a["tenant_id"], a["name"], a["plan"], a["region"], a["storage_used_gib"], a["storage_limit_gib"]))
            for s in state["service_statuses"]:
                await conn.execute("insert into nimbus.service_statuses values (%s,%s,%s,%s,%s) on conflict (service_id, region)"
                                   " do update set status=excluded.status, incident_id=excluded.incident_id,"
                                   " description=excluded.description",
                                   (s["service_id"], s["region"], s["status"], s["incident_id"], s["description"]))
            for t in state["tickets"]:
                await conn.execute("insert into nimbus.seed_tickets values (%s,%s,%s,%s,%s,%s,%s,%s) on conflict (ticket_id) do update"
                                   " set status=excluded.status, subject=excluded.subject, description=excluded.description",
                                   (t["ticket_id"], t["user_id"], t["tenant_id"], t["service_id"], t["subject"],
                                    t["description"], t["priority"], t["status"]))


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--knowledge", default=str(ROOT / "data" / "knowledge.jsonl"))
    ap.add_argument("--state", default=str(ROOT / "data" / "service_state.json"))
    ap.add_argument("--config", default=None)
    args = ap.parse_args()
    from pathlib import Path
    cfg = load_config(args.config)
    pool = await open_pool()
    await apply_schema(pool)
    await seed_domain(pool, json.loads(Path(args.state).read_text(encoding="utf-8")))
    stats = await index_documents(pool, read_jsonl(Path(args.knowledge)), cfg)
    async with pool.connection() as conn:
        counts = await (await conn.execute(
            "select (select count(*) from vec.chunks) as chunks, (select count(*) from vec.chunks where active) as active,"
            " (select count(*) from nimbus.tickets) as new_tickets, (select count(*) from nimbus.seed_tickets) as seed_tickets"
        )).fetchone()
    print(json.dumps({"index": stats, "totals": counts, "index_version": cfg["rag"]["index_version"]}, ensure_ascii=False))
    await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
