import asyncio
import json

import pytest

from conftest import answer, final, say_text

pytestmark = pytest.mark.asyncio


async def status_of(h, cid):
    return await h.sql("select status, reason, llm_calls, llm_retries, answer, partial_text, ttft_ms"
                       " from app.requests where conversation_id=%s order by started_at", cid)


async def history(h, cid):
    return await h.sql("select role, content from app.messages where conversation_id=%s order by id", cid)


async def test_retry_after_429_then_success(make):
    def script(msgs, n):
        return [{"error": "rate_limit", "retry_after": 0.05}] if n == 1 else [{"text": "Ответ", "usage": (50, 5)}]
    h = await make(script)
    cid = await h.conv()
    code, ev = await h.say(cid, "вопрос")
    assert final(ev)["status"] == "completed"
    r = (await status_of(h, cid))[0]
    assert r["llm_retries"] == 1 and r["llm_calls"] == 1


@pytest.mark.parametrize("kind,reason", [("server", "llm_server"), ("rate_limit", "llm_rate_limit"),
                                         ("timeout", "llm_timeout")])
async def test_persistent_llm_failure_is_bounded(make, kind, reason):
    h = await make(lambda msgs, n: [{"error": kind, "retry_after": 0.01}])
    cid = await h.conv()
    code, ev = await h.say(cid, "вопрос")
    f = final(ev)
    assert f["status"] == "failed" and f["reason"] == reason
    assert h.provider.calls == 3          # 1 + retries=2
    assert not await history(h, cid)      # неуспешный запрос не попадает в историю


async def test_real_timeout_uses_deadline(make, cfg):
    cfg["llm"]["timeout_s"] = 0.3
    cfg["llm"]["retries"] = 1
    h = await make(lambda msgs, n: [{"sleep": 5}, {"text": "поздно"}], cfg)
    cid = await h.conv()
    code, ev = await h.say(cid, "вопрос")
    assert final(ev)["reason"] == "llm_timeout"
    assert h.provider.calls == 2


async def test_partial_output_is_not_glued_or_saved(make):
    def script(msgs, n):
        return [{"text": "Начало ответа"}, {"error": "server"}]
    h = await make(script)
    cid = await h.conv()
    code, ev = await h.say(cid, "вопрос", key="k1")
    f = final(ev)
    assert f["status"] == "failed" and f["partial_discarded"] and "after_partial" in f["reason"]
    assert h.provider.calls == 1          # после выдачи текста повтора внутри запроса нет
    r = (await status_of(h, cid))[0]
    assert r["answer"] is None and r["partial_text"].startswith("Начало")
    assert not await history(h, cid)
    # повтор того же запроса тем же ключом = новая генерация с нуля
    h.provider.script = say_text("Новый полный ответ")
    code, ev = await h.say(cid, "вопрос", key="k1")
    assert answer(ev).strip() == "Новый полный ответ"
    assert [m["content"] for m in await history(h, cid)] == ["вопрос", "Новый полный ответ "]


async def test_message_idempotency_replay_and_conflict(make):
    h = await make(say_text("Один ответ"))
    cid = await h.conv()
    await h.say(cid, "вопрос", key="same")
    code, ev = await h.say(cid, "вопрос", key="same")
    assert code == 200 and ev[0][1].get("replayed") and h.provider.calls == 1
    code, body = await h.say(cid, "другой вопрос", key="same")
    assert code == 422


async def test_step_limit_and_repeated_calls(make, cfg):
    def loop(msgs, n):
        return [{"tool": "get_service_status", "args": {"service_id": ["upload", "auth", "search"][n % 3]}}]
    h = await make(loop)
    cid = await h.conv()
    code, ev = await h.say(cid, "статус?")
    f = final(ev)
    assert f["status"] == "limit"
    assert h.provider.calls == cfg["budget"]["max_llm_calls"]

    h2 = await make(lambda msgs, n: [{"tool": "get_account", "args": {}}] * 3)
    cid = await h2.conv()
    code, ev = await h2.say(cid, "тариф?")
    assert final(ev) == {**final(ev), "status": "limit", "reason": "repeated_tool_calls"}
    rows = await h2.sql("select t.status from app.tool_calls t join app.requests r on r.id=t.request_id"
                        " where r.conversation_id=%s order by t.id", cid)
    assert [r["status"] for r in rows] == ["ok", "duplicate", "duplicate"]


async def test_tool_budget(make, cfg):
    cfg["budget"]["max_tool_calls"] = 2
    h = await make(lambda msgs, n: [{"tool": "get_service_status", "args": {"service_id": s}}
                                    for s in ("upload", "auth", "search")], cfg)
    cid = await h.conv()
    code, ev = await h.say(cid, "статус всего")
    assert final(ev)["reason"] == "max_tool_calls"


async def test_input_budget_trims_history_first(make, cfg):
    cfg["budget"]["max_input_tokens"] = 2200
    h = await make(say_text("ok " * 5))
    cid = await h.conv()
    for i in range(4):
        await h.say(cid, f"вопрос {i} " + "длинный текст " * 60)
    meta = (await h.sql("select meta from app.requests where conversation_id=%s order by started_at desc limit 1", cid))[0]["meta"]
    assert meta["context"]["dropped"]["history"] > 0
    assert meta["context"]["estimated_input_tokens"] <= 2200 or meta["context"]["dropped"]["docs"] > 0


async def test_concurrent_requests_same_conversation_conflict(make):
    h = await make(lambda msgs, n: [{"sleep": 0.5}, {"text": "готово"}])
    cid = await h.conv()
    other = await h.conv()
    r1, r2, r3 = await asyncio.gather(h.say(cid, "первый"), h.say(cid, "второй"), h.say(other, "третий"))
    codes = sorted([r1[0], r2[0]])
    assert codes == [200, 409]
    assert r3[0] == 200 and final(r3[1])["status"] == "completed"


async def test_cancel_stops_agent_loop(make):
    h = await make(lambda msgs, n: [{"text": "очень " * 50, "delay": 0.05}])
    cid = await h.conv()
    task = asyncio.create_task(h.say(cid, "длинный ответ"))
    for _ in range(50):
        rows = await h.sql("select id from app.requests where conversation_id=%s and status='running'", cid)
        if rows:
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.3)
    r = await h.http.post(f"/v1/requests/{rows[0]['id']}/cancel", headers=h.h("alice"))
    assert r.json()["cancelled"]
    await task
    st = (await status_of(h, cid))[0]
    assert st["status"] == "cancelled" and st["answer"] is None
    assert not await history(h, cid)


async def test_vector_store_unavailable_degrades(make, monkeypatch):
    import nimbus.agent as agent_mod

    async def broken(*a, **k):
        raise ConnectionError("vector store down")
    monkeypatch.setattr(agent_mod, "search", broken)
    h = await make(say_text("Поиск по документации недоступен."))
    cid = await h.conv()
    code, ev = await h.say(cid, "лимит файла?")
    assert final(ev)["status"] == "completed"
    assert any(e == "status" and d.get("degraded") for e, d in ev)
    assert "поиск по документации сейчас недоступен" in h.provider.seen_messages[0][0]["content"]


async def test_domain_http_error_is_controlled(make):
    def script(msgs, n):
        return [{"tool": "get_account", "args": {}}] if n == 1 else [{"text": "Сервис учётных записей недоступен."}]
    h = await make(script)
    await h.app.state.ctx.domain.http.post(
        "/_test/faults", json={"kind": "account_500", "count": 1}, headers=h.h("alice"))
    cid = await h.conv()
    code, ev = await h.say(cid, "тариф?")
    assert final(ev)["status"] == "completed"
    tool_msg = [m for m in h.provider.seen_messages[1] if m["role"] == "tool"][0]
    assert json.loads(tool_msg["content"])["error"] == "domain_error"


def proposal_script(desc="Загрузка очень медленная"):
    def script(msgs, n):
        if msgs[-1]["role"] == "user":
            return [{"tool": "create_ticket", "args": {"service_id": "upload", "subject": "Медленная загрузка",
                                                         "description": desc, "priority": "P2"}}]
        return [{"text": "Предложение готово, подтвердите."}]
    return script


async def get_proposals(h, cid):
    return (await h.http.get(f"/v1/conversations/{cid}/proposals", headers=h.h("alice"))).json()


async def confirm(h, p, key, user="alice", content_hash=None):
    r = await h.http.post(f"/v1/proposals/{p['id']}/confirm", headers=h.h(user),
                          json={"idempotency_key": key, "content_hash": content_hash or p["content_hash"]})
    return r.status_code, r.json()


async def tickets(h):
    return await h.sql("select ticket_id, user_id, tenant_id from nimbus.tickets where space=%s", h.space)


async def test_proposal_requires_confirmation_once(make):
    h = await make(proposal_script())
    cid = await h.conv()
    code, ev = await h.say(cid, "Подготовь обращение")
    assert any(e == "proposal" for e, _ in ev)
    assert not await tickets(h)
    [p] = await get_proposals(h, cid)
    assert (await confirm(h, p, "k", user="anton"))[0] == 404
    assert (await confirm(h, p, "k", content_hash="0000"))[0] == 409
    code, body = await confirm(h, p, "k")
    assert code == 201 and body["ticket_id"].startswith("T")
    code2, body2 = await confirm(h, p, "k")
    assert code2 == 200 and body2["ticket_id"] == body["ticket_id"] and body2["replayed"]
    code3, body3 = await confirm(h, p, "k-other")
    assert body3["ticket_id"] == body["ticket_id"]
    t = await tickets(h)
    assert len(t) == 1 and t[0]["user_id"] == "alice" and t[0]["tenant_id"] == "aurora"


async def test_lost_write_response_returns_same_ticket(make):
    h = await make(proposal_script())
    cid = await h.conv()
    await h.say(cid, "Подготовь обращение")
    [p] = await get_proposals(h, cid)
    await h.app.state.ctx.domain.http.post("/_test/faults", json={"kind": "lost_write_response_once", "count": 1},
                                           headers=h.h("alice"))
    code, body = await confirm(h, p, "create-2")
    assert code == 201 and body["attempts"] == 2 and body["replayed"]
    code2, body2 = await confirm(h, p, "create-2")
    assert body2["ticket_id"] == body["ticket_id"]
    assert len(await tickets(h)) == 1


async def test_lost_write_all_retries_then_client_repeat(make):
    h = await make(proposal_script())
    cid = await h.conv()
    await h.say(cid, "Подготовь обращение")
    [p] = await get_proposals(h, cid)
    await h.app.state.ctx.domain.http.post("/_test/faults", json={"kind": "lost_write_response_once", "count": 3},
                                           headers=h.h("alice"))
    code, body = await confirm(h, p, "create-x")
    assert code == 502 and body["status"] == "outcome_unknown"
    code2, body2 = await confirm(h, p, "create-x")
    assert code2 == 201 and len(await tickets(h)) == 1


async def test_outdated_proposal_rejected(make):
    h = await make(proposal_script())
    cid = await h.conv()
    await h.say(cid, "Подготовь обращение")
    [original] = await get_proposals(h, cid)
    h.provider.script = proposal_script("Проблема только с файлом report.csv")
    await h.say(cid, "Измени текст: проблема только с report.csv; пока не отправляй")
    code, body = await confirm(h, original, "create-3")
    assert code == 409 and body["error"] == "proposal_outdated"
    assert not await tickets(h)


async def test_new_message_invalidates_pending_proposal(make):
    h = await make(proposal_script())
    cid = await h.conv()
    await h.say(cid, "Подготовь обращение")
    h.provider.script = say_text("да, понял")
    await h.say(cid, "да")
    [p] = await get_proposals(h, cid)
    assert p["status"] == "superseded"
    assert (await confirm(h, p, "k"))[0] == 409
