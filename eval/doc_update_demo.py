"""Демонстрация обновления документа на копии данных.

Берётся отдельный тестовый документ (demo_token_ttl), индексируется v1, агент отвечает;
затем в копии корпуса v1 становится obsolete, появляется v2 с другим значением, переиндексация;
агент отвечает уже по v2. Основной корпус (data/knowledge.jsonl) не меняется, тестовый документ
в конце удаляется из индекса (--keep оставляет его).
"""
import argparse
import asyncio
import json
import shutil

from nimbus.client import Client
from nimbus.config import ROOT, load_config
from nimbus.db import open_pool
from nimbus.knowledge import index_documents

DOC = {"document_id": "demo_token_ttl", "title": "Срок жизни API-токена", "scope": "public", "tenant_id": None,
       "source_kind": "manual"}


async def reindex(docs):
    pool = await open_pool()
    stats = await index_documents(pool, docs, load_config())
    async with pool.connection() as conn:
        rows = await (await conn.execute("select chunk_id, version, active from vec.chunks where document_id=%s"
                                         " order by version", (DOC["document_id"],))).fetchall()
    await pool.close()
    return stats, rows


async def drop():
    pool = await open_pool()
    async with pool.connection() as conn:
        await conn.execute("delete from vec.chunks where document_id=%s", (DOC["document_id"],))
        await conn.execute("delete from app.documents where document_id=%s", (DOC["document_id"],))
    await pool.close()


def ask(question):
    c = Client("alice", "demo-doc-update")
    r = c.send(c.new_conversation(), question)
    return r["text"].strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()
    work = ROOT / "var" / "demo_corpus"
    work.mkdir(parents=True, exist_ok=True)
    shutil.copy(ROOT / "data" / "knowledge.jsonl", work / "knowledge.jsonl")
    q = "Сколько живёт API-токен NimbusDesk?"
    v1 = dict(DOC, version=1, status="current", text="API-токен действует 30 дней, затем его нужно выпустить заново.")
    v2 = dict(DOC, version=2, status="current", text="API-токен действует 7 дней, затем его нужно выпустить заново.")
    log = {}
    with open(work / "knowledge.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(v1, ensure_ascii=False) + "\n")
    log["index_v1"], log["chunks_v1"] = asyncio.run(reindex([v1]))
    log["index_v1_again"], _ = asyncio.run(reindex([v1]))
    log["answer_v1"] = ask(q)
    with open(work / "knowledge.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(v2, ensure_ascii=False) + "\n")
    log["index_v2"], log["chunks_v2"] = asyncio.run(reindex([dict(v1, status="obsolete"), v2]))
    log["answer_v2"] = ask(q)
    if not args.keep:
        asyncio.run(drop())
    if not log["answer_v1"] or not log["answer_v2"]:
        print("нет ответа модели (квота или сеть), повторный запуск позже", flush=True)
        raise SystemExit(75)
    out = ROOT / "results" / "doc_update_demo.json"
    out.write_text(json.dumps(log, ensure_ascii=False, indent=2, default=str))
    print(json.dumps(log, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
