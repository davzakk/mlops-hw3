import asyncio
import hashlib
import json
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from nimbus import memory
from nimbus.agent import run_request
from nimbus.config import ROOT, identities_from_env, load_config
from nimbus.db import apply_schema, open_pool
from nimbus.llm import LLMClient
from nimbus.tools import DomainClient
from nimbus.tracing import setup_tracing, tracer

SPACE_RE = re.compile(r"^[a-zA-Z0-9_.:-]{1,80}$")


def create_app(cfg=None, llm_provider=None, domain_transport=None):
    tasks = {}

    @asynccontextmanager
    async def lifespan(app):
        await startup(app)
        yield
        await shutdown(app)

    app = FastAPI(title="NimbusDesk support agent", lifespan=lifespan)

    async def startup(app):
        setup_tracing("nimbus-agent")
        c = cfg or load_config()
        pool = await open_pool()
        await apply_schema(pool)
        async with pool.connection() as conn:
            await conn.execute("update app.requests set status='failed', reason='interrupted_by_restart', finished_at=now()"
                               " where status='running'")
        app.state.ctx = SimpleNamespace(
            cfg=c, pool=pool, llm=LLMClient(c, llm_provider),
            domain=DomainClient(os.environ.get("DOMAIN_URL", "http://127.0.0.1:8081"), transport=domain_transport,
                                timeout=c["budget"]["tool_timeout_s"]))

    async def shutdown(app):
        for t in list(tasks.values()):
            t.cancel()
        await app.state.ctx.domain.close()
        await app.state.ctx.pool.close()

    async def who(request: Request, authorization: str = Header(default=""), x_space: str = Header(default="main")):
        token = authorization.removeprefix("Bearer ").strip()
        user_id = identities_from_env().get(token)
        if not token or not user_id:
            raise HTTPException(401, "unknown token")
        if not SPACE_RE.match(x_space):
            raise HTTPException(400, "bad space")
        async with request.app.state.ctx.pool.connection() as conn:
            row = await (await conn.execute("select * from nimbus.identities where user_id=%s", (user_id,))).fetchone()
        if not row:
            raise HTTPException(503, "identities not seeded, run make seed")
        return {**row, "space": x_space, "token": token}

    def admin(x_admin_token: str = Header(default="")):
        if not os.environ.get("ADMIN_TOKEN") or x_admin_token != os.environ["ADMIN_TOKEN"]:
            raise HTTPException(403, "admin only")

    @app.get("/health")
    async def health(request: Request, llm: bool = False):
        ctx = request.app.state.ctx
        out = {"app": "ok", "config": ctx.cfg["version"], "config_hash": ctx.cfg["hash"], "code": ctx.cfg["code_version"]}
        try:
            async with ctx.pool.connection() as conn:
                r = await (await conn.execute(
                    "select (select count(*) from vec.chunks where active) as chunks,"
                    " (select count(*) from app.conversations) as conversations")).fetchone()
            out["postgres"] = "ok"
            out["vector_store"] = {"status": "ok", "active_chunks": r["chunks"]}
        except Exception as e:
            out["postgres"] = f"error: {type(e).__name__}"
        try:
            resp = await ctx.domain.http.get("/health")
            out["domain"] = "ok" if resp.status_code == 200 else f"http {resp.status_code}"
        except httpx.HTTPError as e:
            out["domain"] = f"error: {type(e).__name__}"
        if llm:
            prov = getattr(ctx.llm.provider, "client", None)
            if prov is None:
                out["llm"] = "mock"
            else:
                try:
                    t0 = time.monotonic()
                    ids = [m.id async for m in prov.models.list()]
                    found = ctx.cfg["llm"]["model"] in ids
                    out["llm"] = {"status": "ok" if found else "model_not_listed", "model": ctx.cfg["llm"]["model"],
                                  "latency_ms": int((time.monotonic() - t0) * 1000)}
                except Exception as e:
                    out["llm"] = {"status": "error", "error": type(e).__name__, "detail": str(e)[:120]}
        ok = out.get("postgres") == "ok" and out.get("domain") == "ok"
        return JSONResponse(out, status_code=200 if ok else 503)

    # ---------- диалоги ----------
    @app.post("/v1/conversations")
    async def new_conversation(request: Request, w=Depends(who)):
        cid = uuid.uuid4()
        async with request.app.state.ctx.pool.connection() as conn:
            await conn.execute("insert into app.conversations (id, space, user_id, tenant_id) values (%s,%s,%s,%s)",
                               (cid, w["space"], w["user_id"], w["tenant_id"]))
        return {"conversation_id": str(cid)}

    async def own_conversation(conn, cid, w):
        try:
            cid = uuid.UUID(str(cid))
        except ValueError:
            raise HTTPException(404, "conversation not found")
        row = await (await conn.execute("select * from app.conversations where id=%s", (cid,))).fetchone()
        if not row or row["user_id"] != w["user_id"] or row["space"] != w["space"]:
            raise HTTPException(404, "conversation not found")
        return row

    @app.get("/v1/conversations")
    async def list_conversations(request: Request, w=Depends(who)):
        async with request.app.state.ctx.pool.connection() as conn:
            return await (await conn.execute(
                "select id, created_at from app.conversations where user_id=%s and space=%s order by created_at",
                (w["user_id"], w["space"]))).fetchall()

    @app.get("/v1/conversations/{cid}/messages")
    async def list_messages(cid: str, request: Request, w=Depends(who)):
        async with request.app.state.ctx.pool.connection() as conn:
            await own_conversation(conn, cid, w)
            return await (await conn.execute(
                "select role, content, request_id, created_at from app.messages where conversation_id=%s order by id",
                (cid,))).fetchall()

    class MessageIn(BaseModel):
        model_config = ConfigDict(extra="forbid")
        text: str = Field(min_length=1, max_length=4000)
        idempotency_key: str | None = Field(default=None, max_length=200)

    def sse(event, data):
        return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"

    @app.post("/v1/conversations/{cid}/messages")
    async def post_message(cid: str, body: MessageIn, request: Request, w=Depends(who)):
        ctx = request.app.state.ctx
        input_hash = hashlib.sha256(body.text.encode()).hexdigest()[:16]
        rid = uuid.uuid4()
        async with ctx.pool.connection() as conn:
            conv = await own_conversation(conn, cid, w)
            if body.idempotency_key:
                old = await (await conn.execute(
                    "select * from app.requests where conversation_id=%s and idempotency_key=%s",
                    (conv["id"], body.idempotency_key))).fetchone()
                if old:
                    if old["input_hash"] != input_hash:
                        raise HTTPException(422, "idempotency_key reused with different text")
                    if old["status"] == "running":
                        raise HTTPException(409, "request with this idempotency_key is still running")
                    if old["status"] == "completed":
                        return StreamingResponse(replay(old), media_type="text/event-stream")
                    # неуспешная попытка: начинаем заново, старое начало ответа не используется
                    await conn.execute("update app.requests set idempotency_key=idempotency_key||'#'||id::text where id=%s",
                                       (old["id"],))
            try:
                async with conn.transaction():
                    await conn.execute(
                        "insert into app.requests (id, space, conversation_id, user_id, user_text, idempotency_key,"
                        " input_hash, config_version, config_hash, status) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,'running')",
                        (rid, w["space"], conv["id"], w["user_id"], body.text, body.idempotency_key, input_hash,
                         ctx.cfg["version"], ctx.cfg["hash"]))
                    # новая реплика пользователя делает прежнее предложение обращения недействительным
                    await conn.execute("update app.proposals set status='superseded' where conversation_id=%s and status='pending'",
                                       (conv["id"],))
            except psycopg.errors.UniqueViolation:
                raise HTTPException(409, "conversation busy: another request is running in this conversation")

        queue = asyncio.Queue()

        async def emit(event, data):
            await queue.put((event, data))

        async def work():
            try:
                status, reason, answer, meta = await run_request(ctx, w, conv["id"], rid, body.text, emit)
                if status == "completed":
                    await emit("done", {"status": status, "citations": meta.get("citations"),
                                        "config_version": meta["config_version"], "trace_id": meta.get("trace_id")})
                else:
                    await emit("error", {"status": status, "reason": reason, "partial_discarded": bool(answer),
                                         "trace_id": meta.get("trace_id")})
            except Exception as e:  # непредвиденная ошибка всё равно фиксирует состояние запроса
                async with ctx.pool.connection() as c2:
                    await c2.execute("update app.requests set status='failed', reason=%s, finished_at=now()"
                                     " where id=%s and status='running'", (f"internal:{type(e).__name__}", rid))
                await emit("error", {"status": "failed", "reason": "internal_error"})
            finally:
                await queue.put(None)

        task = asyncio.create_task(work())
        tasks[str(rid)] = task
        task.add_done_callback(lambda _: tasks.pop(str(rid), None))

        async def stream():
            try:
                yield sse("meta", {"request_id": str(rid), "conversation_id": str(conv["id"]),
                                   "config_version": ctx.cfg["version"]})
                while True:
                    item = await queue.get()
                    if item is None:
                        break
                    yield sse(*item)
            finally:
                if not task.done():
                    task.cancel()  # клиент ушёл: цикл агента останавливается, запрос помечается cancelled

        return StreamingResponse(stream(), media_type="text/event-stream", headers={"X-Request-Id": str(rid)})

    async def replay(old):
        yield sse("meta", {"request_id": str(old["id"]), "conversation_id": str(old["conversation_id"]),
                           "config_version": old["config_version"], "replayed": True})
        yield sse("delta", {"text": old["answer"]})
        yield sse("done", {"status": "completed", "replayed": True, "citations": old["meta"].get("citations")})

    @app.get("/v1/requests/{rid}")
    async def get_request(rid: uuid.UUID, request: Request, w=Depends(who)):
        async with request.app.state.ctx.pool.connection() as conn:
            row = await (await conn.execute(
                "select id, conversation_id, status, reason, config_version, ttft_ms, total_ms, llm_calls, llm_retries,"
                " tokens_in, tokens_out, cost_usd, tool_calls, answer, trace_id, meta, user_id, space"
                " from app.requests where id=%s", (rid,))).fetchone()
        if not row or row["user_id"] != w["user_id"] or row["space"] != w["space"]:
            raise HTTPException(404)
        return row

    @app.post("/v1/requests/{rid}/cancel")
    async def cancel_request(rid: uuid.UUID, request: Request, w=Depends(who)):
        await get_request(rid, request, w)
        t = tasks.get(str(rid))
        if t and not t.done():
            t.cancel()
            return {"cancelled": True}
        return {"cancelled": False, "detail": "not running in this process"}

    # ---------- предложения и подтверждение ----------
    @app.get("/v1/conversations/{cid}/proposals")
    async def list_proposals(cid: str, request: Request, w=Depends(who)):
        async with request.app.state.ctx.pool.connection() as conn:
            await own_conversation(conn, cid, w)
            return await (await conn.execute(
                "select id, content, content_hash, status, ticket_id, created_at from app.proposals"
                " where conversation_id=%s order by created_at", (cid,))).fetchall()

    class ConfirmIn(BaseModel):
        model_config = ConfigDict(extra="forbid")
        idempotency_key: str = Field(min_length=1, max_length=200)
        content_hash: str = Field(min_length=4, max_length=64)

    @app.post("/v1/proposals/{pid}/confirm")
    async def confirm(pid: uuid.UUID, body: ConfirmIn, request: Request, w=Depends(who)):
        ctx = request.app.state.ctx
        with tracer().start_as_current_span("proposal.confirm") as sp:
            sp.set_attribute("proposal.id", str(pid))
            sp.set_attribute("idempotency_key", body.idempotency_key)
            res = await do_confirm(ctx, pid, body, w, sp)
            sp.set_attribute("confirm.status", res.status_code)
            return res

    async def do_confirm(ctx, pid, body, w, sp):
        async with ctx.pool.connection() as conn:
            async with conn.transaction():
                p = await (await conn.execute("select * from app.proposals where id=%s for update", (pid,))).fetchone()
                if not p or p["user_id"] != w["user_id"] or p["space"] != w["space"]:
                    return JSONResponse({"error": "proposal_not_found"}, 404)
                conf = await (await conn.execute(
                    "select * from app.confirmations where space=%s and user_id=%s and idempotency_key=%s for update",
                    (w["space"], w["user_id"], body.idempotency_key))).fetchone()
                if conf and conf["proposal_id"] != pid:
                    return JSONResponse({"error": "idempotency_key_reused_for_other_proposal"}, 409)
                if conf and conf["status"] == "done":
                    return JSONResponse({"status": "created", "ticket_id": conf["ticket_id"], "replayed": True}, 200)
                if p["content_hash"] != body.content_hash:
                    return JSONResponse({"error": "content_mismatch", "detail": "предложение изменилось, нужно новое подтверждение"}, 409)
                if p["status"] == "superseded":
                    return JSONResponse({"error": "proposal_outdated", "detail": "есть более новое предложение или диалог продолжен"}, 409)
                if p["status"] == "confirmed":
                    return JSONResponse({"status": "already_confirmed", "ticket_id": p["ticket_id"]}, 200)
                await conn.execute(
                    "insert into app.confirmations (space, user_id, idempotency_key, proposal_id, status, attempts)"
                    " values (%s,%s,%s,%s,'in_progress',0) on conflict (space, user_id, idempotency_key) do nothing",
                    (w["space"], w["user_id"], body.idempotency_key, pid))
        content = p["content"]
        ticket, last_err = None, None
        for attempt in range(3):
            try:
                # ключ идемпотентности у HTTP-сервиса = id предложения: одно предложение -> одно обращение
                resp = await ctx.domain.create_ticket(w, content, f"proposal-{pid}")
                if resp.status_code in (200, 201):
                    ticket = resp.json()
                    break
                if resp.status_code < 500:
                    last_err = f"http {resp.status_code}: {resp.text[:200]}"
                    break
                last_err = f"http {resp.status_code}"
            except (httpx.HTTPError, ValueError) as e:
                # оборванный ответ или нечитаемое тело: исход записи неизвестен, повторяем с тем же ключом
                last_err = type(e).__name__
                sp.add_event("domain.write_lost", {"attempt": attempt + 1, "error": last_err})
            await asyncio.sleep(0.2 * (attempt + 1))
        async with ctx.pool.connection() as conn:
            async with conn.transaction():
                if ticket:
                    await conn.execute("update app.proposals set status='confirmed', ticket_id=%s where id=%s",
                                       (ticket["ticket_id"], pid))
                    await conn.execute("update app.confirmations set status='done', ticket_id=%s, attempts=attempts+%s,"
                                       " updated_at=now() where space=%s and user_id=%s and idempotency_key=%s",
                                       (ticket["ticket_id"], attempt + 1, w["space"], w["user_id"], body.idempotency_key))
                else:
                    await conn.execute("update app.confirmations set status='unknown', attempts=attempts+3, updated_at=now()"
                                       " where space=%s and user_id=%s and idempotency_key=%s",
                                       (w["space"], w["user_id"], body.idempotency_key))
        if ticket:
            return JSONResponse({"status": "created", "ticket_id": ticket["ticket_id"], "attempts": attempt + 1,
                                 "replayed": ticket.get("replayed", False)}, 201)
        return JSONResponse({"status": "outcome_unknown", "error": last_err,
                             "detail": "повторите подтверждение с тем же idempotency_key"}, 502)

    # ---------- память ----------
    class MemoryIn(BaseModel):
        model_config = ConfigDict(extra="forbid")
        key: str = Field(pattern=r"^[a-z0-9_]{1,64}$")
        value: str = Field(min_length=1, max_length=500)

    class MemoryValue(BaseModel):
        model_config = ConfigDict(extra="forbid")
        value: str = Field(min_length=1, max_length=500)

    @app.get("/v1/memory")
    async def get_memory(request: Request, w=Depends(who)):
        return await memory.list_facts(request.app.state.ctx.pool, w)

    @app.post("/v1/memory")
    async def post_memory(body: MemoryIn, request: Request, w=Depends(who)):
        ctx = request.app.state.ctx
        return await memory.remember(ctx.pool, ctx.cfg, w, body.key, body.value)

    @app.put("/v1/memory/{key}")
    async def put_memory(key: str, body: MemoryValue, request: Request, w=Depends(who)):
        ctx = request.app.state.ctx
        row = await memory.update(ctx.pool, ctx.cfg, w, key, body.value)
        if not row:
            raise HTTPException(404, "fact not found")
        return row

    @app.delete("/v1/memory/{key}")
    async def delete_memory(key: str, request: Request, w=Depends(who)):
        row = await memory.delete(request.app.state.ctx.pool, w, key)
        if not row:
            raise HTTPException(404, "fact not found")
        return row

    # ---------- служебное ----------
    class FaultIn(BaseModel):
        space: str = Field(pattern=r"^[a-zA-Z0-9_.:-]{1,80}$")
        kind: str = Field(pattern="^(stale_vector_memory)$")
        count: int = Field(default=1, ge=0, le=10)

    @app.post("/admin/faults", dependencies=[Depends(admin)])
    async def arm_fault(body: FaultIn, request: Request):
        if os.environ.get("APP_FAULTS") != "1" or body.space == "main":
            raise HTTPException(404)
        async with request.app.state.ctx.pool.connection() as conn:
            await conn.execute("insert into app.faults values (%s,%s,%s) on conflict (space, kind)"
                               " do update set remaining=excluded.remaining", (body.space, body.kind, body.count))
        return {"armed": body.kind}

    @app.post("/admin/memory/rebuild", dependencies=[Depends(admin)])
    async def rebuild_memory(request: Request):
        ctx = request.app.state.ctx
        return {"reindexed_facts": await memory.rebuild_index(ctx.pool, ctx.cfg)}

    @app.get("/", response_class=HTMLResponse)
    async def index_page():
        return (ROOT / "nimbus" / "static" / "index.html").read_text(encoding="utf-8")

    return app
