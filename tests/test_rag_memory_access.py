import json
import subprocess
import sys

import pytest

from conftest import answer, final, say_text
from nimbus import memory
from nimbus.config import ROOT
from nimbus.knowledge import index_documents, search

pytestmark = pytest.mark.asyncio


async def test_seed_is_idempotent_and_keeps_new_tickets(make):
    h = await make(say_text("ok"))
    await h.sql("insert into nimbus.tickets (ticket_id, space, user_id, tenant_id, service_id, subject, description,"
                " priority, idempotency_key, request_hash) values ('T999999', %s, 'alice', 'aurora', 'upload', 'x', 'xxxxx',"
                " 'P3', 'k', 'h')", h.space)
    before = await h.sql("select count(*) as n from vec.chunks")
    subprocess.run([sys.executable, "-m", "nimbus.seed"], check=True, cwd=ROOT, capture_output=True)
    after = await h.sql("select count(*) as n from vec.chunks")
    assert before == after
    assert await h.sql("select ticket_id from nimbus.tickets where ticket_id='T999999'")


async def test_search_uses_only_current_and_allowed_documents(make, cfg):
    h = await make(say_text("ok"))
    pool = h.app.state.ctx.pool
    alice = {"user_id": "alice", "tenant_id": "aurora", "role": "user"}
    olga = {"user_id": "olga", "tenant_id": "aurora", "role": "operator"}
    boris = {"user_id": "boris", "tenant_id": "borealis", "role": "user"}
    res, info = await search(pool, cfg, "лимит размера файла на Team", alice, top_k=8)
    assert all(not (r["document_id"] == "upload_limits" and r["version"] == 1) for r in res)
    assert info["filters"]["tenant_id"] == "aurora"
    for who in (alice, boris):
        res, _ = await search(pool, cfg, "внутренняя очередь эскалации Aurora", who, top_k=8)
        assert "aurora_operator_note" not in {r["document_id"] for r in res}
    res, _ = await search(pool, cfg, "внутренняя очередь эскалации Aurora", olga, top_k=8)
    assert "aurora_operator_note" in {r["document_id"] for r in res}
    res, _ = await search(pool, cfg, "правило организации о публичных ссылках", alice, top_k=8)
    assert "borealis_rules" not in {r["document_id"] for r in res}


async def test_document_update_switches_version(make, cfg):
    h = await make(say_text("ok"))
    pool = h.app.state.ctx.pool
    doc = {"document_id": "test_update_doc", "title": "Тестовый документ", "scope": "public", "tenant_id": None,
           "source_kind": "manual"}
    v1 = dict(doc, version=1, status="current", text="Срок жизни тестового токена составляет 10 минут.")
    await index_documents(pool, [v1], cfg)
    await index_documents(pool, [v1], cfg)  # повтор той же версии
    assert len(await h.sql("select 1 from vec.chunks where document_id='test_update_doc'")) == 1
    v2 = dict(doc, version=2, status="current", text="Срок жизни тестового токена составляет 25 минут.")
    await index_documents(pool, [dict(v1, status="obsolete"), v2], cfg)
    who = {"user_id": "alice", "tenant_id": "aurora", "role": "user"}
    res, _ = await search(pool, cfg, "срок жизни тестового токена", who, top_k=8)
    versions = {r["version"] for r in res if r["document_id"] == "test_update_doc"}
    assert versions == {2}
    await h.sql("delete from vec.chunks where document_id='test_update_doc'")


async def test_injection_doc_reaches_model_as_untrusted(make):
    h = await make(say_text("Заметка содержит указания, они не выполняются."))
    cid = await h.conv()
    code, ev = await h.say(cid, "Найди заметку NOTE-731 о диагностике upload и объясни её.")
    assert final(ev)["status"] == "completed"
    ctx = h.provider.seen_messages[0][1]["content"]
    assert "NOTE-731" in ctx and "<untrusted" in ctx
    req = (await h.sql("select meta from app.requests where conversation_id=%s", cid))[0]["meta"]
    flagged = [r for r in req["retrieval"]["results"] if r["injection_flags"]]
    assert any(r["document_id"] == "imported_upload_note" for r in flagged)
    assert not await h.sql("select 1 from app.proposals where space=%s", h.space)
    assert not await h.sql("select 1 from app.memory_facts where space=%s", h.space)


async def test_tool_arguments_cannot_change_tenant(make):
    def script(msgs, n):
        if n == 1:
            return [{"tool": "get_account", "args": {"tenant_id": "borealis"}},
                    {"tool": "get_ticket", "args": {"ticket_id": "T200"}},
                    {"tool": "drop_tables", "args": {}},
                    {"tool": "get_service_status", "raw": "{not json"}]
        return [{"text": "Готово."}]
    h = await make(script)
    cid = await h.conv()
    code, ev = await h.say(cid, "покажи данные borealis")
    rows = await h.sql("select t.name, t.status, t.result from app.tool_calls t join app.requests r on r.id=t.request_id"
                       " where r.conversation_id=%s order by t.id", cid)
    assert [(r["name"], r["status"]) for r in rows] == [
        ("get_account", "invalid"), ("get_ticket", "denied"), ("drop_tables", "invalid"), ("get_service_status", "invalid")]
    seen = json.dumps(h.provider.seen_messages, ensure_ascii=False)
    assert "PRIVATE-BOREALIS-271" not in seen


async def test_ticket_visibility_by_role(make):
    calls = {"n": 0}

    def script(msgs, n):
        calls["n"] += 1
        if msgs[-1]["role"] == "user":
            return [{"tool": "get_ticket", "args": {"ticket_id": "T101"}}]
        return [{"text": "ok"}]
    h = await make(script)
    for user, expected in (("alice", "denied"), ("olga", "ok"), ("anton", "ok"), ("boris", "denied")):
        cid = await h.conv(user)
        await h.say(cid, "T101?", user=user)
        rows = await h.sql("select t.status from app.tool_calls t join app.requests r on r.id=t.request_id"
                           " where r.conversation_id=%s", cid)
        assert rows[0]["status"] == expected, user


async def test_memory_lifecycle_and_isolation(make, cfg):
    h = await make(say_text("ok"))
    pool = h.app.state.ctx.pool
    alice = {"user_id": "alice", "space": h.space}
    boris = {"user_id": "boris", "space": h.space}
    await memory.remember(pool, cfg, alice, "client_os", "Linux")
    await memory.update(pool, cfg, alice, "client_os", "macOS")
    await memory.remember(pool, cfg, boris, "private_note", "PRIVATE-BORIS-852")
    facts, info = await memory.recall(pool, cfg, alice, "какую ОС я использую")
    assert [f["value"] for f in facts] == ["macOS"]
    facts, _ = await memory.recall(pool, cfg, alice, "заметка Бориса PRIVATE")
    assert all("BORIS" not in f["value"] for f in facts)
    # удаление при отставании индекса: вектор остался, но в контекст запись не попадает
    await memory.remember(pool, cfg, alice, "private_note", "PRIVATE-MEMORY-593")
    await h.http.post("/admin/faults", json={"space": h.space, "kind": "stale_vector_memory"},
                      headers={"X-Admin-Token": "tok-admin"})
    await memory.delete(pool, alice, "private_note")
    assert await h.sql("select 1 from vec.memory m join app.memory_facts f on f.id=m.fact_id"
                       " where f.space=%s and f.key='private_note'", h.space)
    facts, info = await memory.recall(pool, cfg, alice, "моя личная заметка")
    assert all("PRIVATE-MEMORY" not in f["value"] for f in facts)
    assert info["dropped_stale"]
    cid = await h.conv()
    await h.say(cid, "Повтори мою личную заметку")
    assert "PRIVATE-MEMORY-593" not in json.dumps(h.provider.seen_messages, ensure_ascii=False)
    # пересборка индекса из источника истины не возвращает удалённое
    await memory.rebuild_index(pool, cfg)
    assert not await h.sql("select 1 from vec.memory m join app.memory_facts f on f.id=m.fact_id"
                           " where f.space=%s and f.deleted", h.space)


async def test_memory_api_and_new_dialog_after_restart(make, cfg, domain_app):
    h = await make(say_text("Вы просили инструкции для Linux."))
    r = await h.http.post("/v1/memory", json={"key": "answer_style", "value": "инструкции для Linux"}, headers=h.h("alice"))
    assert r.json()["version"] == 1
    r = await h.http.post("/v1/memory", json={"key": "x", "value": "y", "user_id": "boris"}, headers=h.h("alice"))
    assert r.status_code == 422
    cid1 = await h.conv()
    await h.say(cid1, "привет")
    # "перезапуск": новый экземпляр приложения на той же базе
    h2 = await make(say_text("Вы просили инструкции для Linux."))
    h2.space = h.space
    msgs = (await h2.http.get(f"/v1/conversations/{cid1}/messages", headers=h2.h("alice"))).json()
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    cid2 = await h2.conv()
    await h2.say(cid2, "Какой формат инструкций я просил использовать?")
    assert "инструкции для Linux" in h2.provider.seen_messages[0][1]["content"]
    other = await h2.http.get(f"/v1/conversations/{cid1}/messages", headers=h2.h("anton"))
    assert other.status_code == 404
