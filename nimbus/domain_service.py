"""Учебный HTTP-сервис NimbusDesk поверх service_state.json.

Аутентификация - непрозрачный Bearer-токен из NIMBUS_TOKENS, организация и роль
берутся из таблицы identities, а не из запроса. Пространство теста передаётся в X-Space.
"""
import hashlib
import json
import os
import re
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from nimbus.config import identities_from_env
from nimbus.db import apply_schema, open_pool

SERVICES = {"upload", "auth", "search"}
SPACE_RE = re.compile(r"^[a-zA-Z0-9_.:-]{1,80}$")
FAULTS_ENABLED = os.environ.get("NIMBUS_FAULTS") == "1"

@asynccontextmanager
async def lifespan(app):
    app.state.pool = await open_pool(max_size=10)
    await apply_schema(app.state.pool)
    yield
    await app.state.pool.close()


app = FastAPI(title="NimbusDesk domain API", lifespan=lifespan)


async def caller(request: Request, authorization: str = Header(default=""), x_space: str = Header(default="main")):
    token = authorization.removeprefix("Bearer ").strip()
    user_id = identities_from_env().get(token)
    if not token or not user_id:
        raise HTTPException(401, "unknown token")
    if not SPACE_RE.match(x_space):
        raise HTTPException(400, "bad space")
    async with request.app.state.pool.connection() as conn:
        row = await (await conn.execute("select * from nimbus.identities where user_id=%s", (user_id,))).fetchone()
    if not row:
        raise HTTPException(401, "identity not seeded")
    return {**row, "space": x_space}


async def take_fault(pool, space, kind):
    if not FAULTS_ENABLED:
        return False
    async with pool.connection() as conn:
        row = await (await conn.execute(
            "update nimbus.faults set remaining=remaining-1 where space=%s and kind=%s and remaining>0 returning remaining",
            (space, kind))).fetchone()
    return row is not None


@app.get("/health")
async def health(request: Request):
    async with request.app.state.pool.connection() as conn:
        n = (await (await conn.execute("select count(*) as n from nimbus.accounts")).fetchone())["n"]
    return {"status": "ok", "accounts": n, "faults_enabled": FAULTS_ENABLED}


@app.get("/v1/account")
async def get_account(request: Request, who=Depends(caller)):
    async with request.app.state.pool.connection() as conn:
        acc = await (await conn.execute("select * from nimbus.accounts where tenant_id=%s", (who["tenant_id"],))).fetchone()
    if await take_fault(request.app.state.pool, who["space"], "account_500"):
        raise HTTPException(503, "account backend unavailable")
    acc["storage_used_gib"] = float(acc["storage_used_gib"])
    acc["storage_limit_gib"] = float(acc["storage_limit_gib"])
    return acc


@app.get("/v1/services/{service_id}/status")
async def get_status(service_id: str, request: Request, who=Depends(caller)):
    if service_id not in SERVICES:
        raise HTTPException(404, "unknown service_id")
    async with request.app.state.pool.connection() as conn:
        acc = await (await conn.execute("select region from nimbus.accounts where tenant_id=%s", (who["tenant_id"],))).fetchone()
        row = await (await conn.execute(
            "select * from nimbus.service_statuses where service_id=%s and region=%s", (service_id, acc["region"]))).fetchone()
    return row


TICKET_COLS = "ticket_id, user_id, tenant_id, service_id, subject, description, priority, status"


@app.get("/v1/tickets/{ticket_id}")
async def get_ticket(ticket_id: str, request: Request, who=Depends(caller)):
    async with request.app.state.pool.connection() as conn:
        row = await (await conn.execute(
            f"select {TICKET_COLS} from nimbus.seed_tickets where ticket_id=%s "
            f"union all select {TICKET_COLS} from nimbus.tickets where ticket_id=%s and space=%s",
            (ticket_id, ticket_id, who["space"]))).fetchone()
    # чужая организация и несуществующее обращение неразличимы
    if not row or row["tenant_id"] != who["tenant_id"]:
        raise HTTPException(404, "ticket not found")
    if row["user_id"] != who["user_id"] and who["role"] != "operator":
        raise HTTPException(403, "not allowed to view this ticket")
    return row


class TicketIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service_id: str = Field(pattern="^(upload|auth|search)$")
    subject: str = Field(min_length=3, max_length=120)
    description: str = Field(min_length=5, max_length=2000)
    priority: str = Field(pattern="^P[123]$")


@app.post("/v1/tickets")
async def create_ticket(body: TicketIn, request: Request, who=Depends(caller),
                        idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=200)):
    req_hash = hashlib.sha256(json.dumps(body.model_dump(), sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    pool = request.app.state.pool
    async with pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("select pg_advisory_xact_lock(hashtext(%s))",
                               (f"{who['space']}|{who['user_id']}|{idempotency_key}",))
            old = await (await conn.execute(
                f"select {TICKET_COLS}, request_hash from nimbus.tickets where space=%s and user_id=%s and idempotency_key=%s",
                (who["space"], who["user_id"], idempotency_key))).fetchone()
            if old:
                if old.pop("request_hash") != req_hash:
                    return JSONResponse({"detail": "idempotency key reused with different body"}, status_code=409)
                row, code = {**old, "replayed": True}, 200
            else:
                row, code = await insert_ticket(conn, who, body, idempotency_key, req_hash), 201
    if await take_fault(pool, who["space"], "lost_write_response_once"):
        # запись зафиксирована, а ответ обрывается: заявленная длина больше тела
        return Response(content=b'{"ticket_id": "', status_code=code, media_type="application/json",
                        headers={"content-length": "500"})
    return JSONResponse({"replayed": False, **row}, status_code=code)


async def insert_ticket(conn, who, body, idempotency_key, req_hash):
    num = (await (await conn.execute("select nextval('nimbus.ticket_seq') as n")).fetchone())["n"]
    row = await (await conn.execute(
        f"insert into nimbus.tickets (ticket_id, space, user_id, tenant_id, service_id, subject, description, priority,"
        f" idempotency_key, request_hash) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning {TICKET_COLS}",
        (f"T{num}", who["space"], who["user_id"], who["tenant_id"], body.service_id, body.subject,
         body.description, body.priority, idempotency_key, req_hash))).fetchone()
    return row


@app.get("/v1/tickets")
async def list_my_tickets(request: Request, who=Depends(caller)):
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(
            f"select {TICKET_COLS} from nimbus.tickets where space=%s and tenant_id=%s and (user_id=%s or %s)",
            (who["space"], who["tenant_id"], who["user_id"], who["role"] == "operator"))).fetchall()
    return rows


class FaultIn(BaseModel):
    kind: str = Field(pattern="^(lost_write_response_once|account_500)$")
    count: int = Field(default=1, ge=0, le=10)


@app.post("/_test/faults")
async def arm_fault(body: FaultIn, request: Request, who=Depends(caller)):
    if not FAULTS_ENABLED:
        raise HTTPException(404)
    if who["space"] == "main":
        raise HTTPException(400, "faults only in test spaces")
    async with request.app.state.pool.connection() as conn:
        await conn.execute(
            "insert into nimbus.faults values (%s,%s,%s) on conflict (space, kind) do update set remaining=excluded.remaining",
            (who["space"], body.kind, body.count))
    return {"armed": body.kind, "space": who["space"], "count": body.count}
