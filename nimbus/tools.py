import hashlib
import json
import time
import uuid

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

TOOLS_VERSION = "tools-v1"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchArgs(Strict):
    query: str = Field(min_length=2, max_length=300)
    top_k: int = Field(default=4, ge=1, le=8)


class NoArgs(Strict):
    pass


class StatusArgs(Strict):
    service_id: str = Field(pattern="^(upload|auth|search)$")


class TicketArgs(Strict):
    ticket_id: str = Field(pattern=r"^T\d{1,7}$")


class CreateTicketArgs(Strict):
    service_id: str = Field(pattern="^(upload|auth|search)$")
    subject: str = Field(min_length=3, max_length=120)
    description: str = Field(min_length=5, max_length=1000)
    priority: str = Field(pattern="^P[123]$")


ARG_MODELS = {
    "search_knowledge": SearchArgs,
    "get_account": NoArgs,
    "get_service_status": StatusArgs,
    "get_ticket": TicketArgs,
    "create_ticket": CreateTicketArgs,
}

DESCRIPTIONS = {
    "search_knowledge": "Дополнительный поиск по документации NimbusDesk (только действующие и доступные документы). "
                        "Нужен, если фрагментов в DOCS не хватает.",
    "get_account": "Тариф, регион и занятость хранилища организации текущего пользователя. Организация определяется сервером.",
    "get_service_status": "Текущее состояние сервиса в регионе организации пользователя.",
    "get_ticket": "Состояние обращения в поддержку, если пользователь имеет право его видеть.",
    "create_ticket": "Подготовить предложение обращения в поддержку. Не создаёт обращение: пользователь подтверждает "
                     "предложение отдельной командой.",
}

RESULT_SCHEMAS = {
    "search_knowledge": {"results": [{"document_id": "str", "version": "int", "title": "str", "text": "str"}]},
    "get_account": {"tenant_id": "str", "name": "str", "plan": "str", "region": "str",
                    "storage_used_gib": "float", "storage_limit_gib": "float"},
    "get_service_status": {"service_id": "str", "region": "str", "status": "operational|degraded|outage",
                           "incident_id": "str|null", "description": "str"},
    "get_ticket": {"ticket_id": "str", "service_id": "str", "subject": "str", "description": "str",
                   "priority": "str", "status": "str"},
    "create_ticket": {"proposal_id": "uuid", "status": "awaiting_confirmation", "content": "object"},
    "error": {"error": "str", "detail": "str"},
}


def _schema(model):
    s = model.model_json_schema()
    s.pop("title", None)
    for p in s.get("properties", {}).values():
        p.pop("title", None)
    s["additionalProperties"] = False
    return s


TOOL_SCHEMAS = [
    {"type": "function", "function": {"name": name, "description": DESCRIPTIONS[name], "parameters": _schema(model)}}
    for name, model in ARG_MODELS.items()
]


def proposal_hash(content):
    return hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


class DomainClient:
    """Клиент к сервису домена. Токен пользователя пробрасываем как есть, права сервис проверяет сам."""

    def __init__(self, base_url, transport=None, timeout=5.0):
        self.http = httpx.AsyncClient(base_url=base_url, transport=transport, timeout=timeout)

    def headers(self, who):
        return {"Authorization": f"Bearer {who['token']}", "X-Space": who["space"]}

    async def get(self, path, who):
        return await self.http.get(path, headers=self.headers(who))

    async def create_ticket(self, who, content, idem_key):
        return await self.http.post("/v1/tickets", json=content,
                                    headers={**self.headers(who), "Idempotency-Key": idem_key})

    async def close(self):
        await self.http.aclose()


class ToolError(Exception):
    def __init__(self, status, error, detail=""):
        self.status, self.error, self.detail = status, error, detail


class ToolRunner:
    """Исполняет вызовы инструментов, которые запросила модель.

    who приходит из нашего кода, а не от модели. Подменить пользователя через аргументы не выйдет:
    user_id/tenant_id в схемах просто нет, а лишние поля валидация отбрасывает."""

    def __init__(self, ctx, who, request_id, conversation_id):
        self.ctx, self.who = ctx, who
        self.request_id, self.conversation_id = request_id, conversation_id
        self.seen = {}

    def parse(self, name, raw_args):
        if name not in ARG_MODELS:
            raise ToolError("invalid", "unknown_tool", name)
        try:
            data = json.loads(raw_args or "{}")
        except json.JSONDecodeError as e:
            raise ToolError("invalid", "bad_json", str(e))
        try:
            return ARG_MODELS[name].model_validate(data).model_dump()
        except ValidationError as e:
            raise ToolError("invalid", "schema_violation",
                            "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()))

    async def run(self, name, args):
        if name == "search_knowledge":
            from nimbus.knowledge import search
            results, info = await search(self.ctx.pool, self.ctx.cfg, args["query"], self.who, args["top_k"])
            return {"results": [{"document_id": r["document_id"], "version": r["version"], "title": r["title"],
                                 "text": r["text"], "untrusted": bool(r["injection_flags"])} for r in results]}, info
        if name == "create_ticket":
            return await self.propose(args), None
        path = {"get_account": "/v1/account",
                "get_service_status": f"/v1/services/{args.get('service_id')}/status",
                "get_ticket": f"/v1/tickets/{args.get('ticket_id')}"}[name]
        try:
            resp = await self.ctx.domain.get(path, self.who)
        except httpx.HTTPError as e:
            raise ToolError("error", "domain_unavailable", type(e).__name__)
        if resp.status_code in (403, 404):
            raise ToolError("denied", "not_found_or_forbidden", f"HTTP {resp.status_code}")
        if resp.status_code >= 400:
            raise ToolError("error", "domain_error", f"HTTP {resp.status_code}")
        data = resp.json()
        if name == "get_ticket":
            data = {k: data[k] for k in ("ticket_id", "service_id", "subject", "description", "priority", "status")}
        return data, None

    async def propose(self, content):
        pid = uuid.uuid4()
        h = proposal_hash(content)
        async with self.ctx.pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("update app.proposals set status='superseded' where conversation_id=%s and status='pending'",
                                   (self.conversation_id,))
                await conn.execute(
                    "insert into app.proposals (id, space, conversation_id, request_id, user_id, tenant_id, content,"
                    " content_hash, status) values (%s,%s,%s,%s,%s,%s,%s,%s,'pending')",
                    (pid, self.who["space"], self.conversation_id, self.request_id, self.who["user_id"],
                     self.who["tenant_id"], json.dumps(content, ensure_ascii=False), h))
        return {"proposal_id": str(pid), "status": "awaiting_confirmation", "content_hash": h, "content": content}

    async def call(self, step, name, raw_args, span=None):
        """Возвращает (result_for_model, status). Исключения наружу не летят: любая ошибка
        превращается в понятный модели ответ с полем error."""
        t0 = time.monotonic()
        args, info, status = None, None, "ok"
        try:
            args = self.parse(name, raw_args)
            key = f"{name}:{json.dumps(args, sort_keys=True, ensure_ascii=False)}"
            self.seen[key] = self.seen.get(key, 0) + 1
            if self.seen[key] > self.ctx.cfg["budget"]["max_repeat_calls"]:
                raise ToolError("duplicate", "repeated_call", "этот вызов уже выполнен, используй прежний результат")
            result, info = await self.run(name, args)
        except ToolError as e:
            status, result = e.status, {"error": e.error, "detail": e.detail}
        ms = int((time.monotonic() - t0) * 1000)
        async with self.ctx.pool.connection() as conn:
            await conn.execute(
                "insert into app.tool_calls (request_id, step, name, args, status, result, duration_ms)"
                " values (%s,%s,%s,%s,%s,%s,%s)",
                (self.request_id, step, name, json.dumps(args if args is not None else {"raw": raw_args}, ensure_ascii=False),
                 status, json.dumps(result, ensure_ascii=False), ms))
        if span is not None:
            span.set_attribute("tool.status", status)
            span.set_attribute("tool.duration_ms", ms)
            span.set_attribute("input.value", json.dumps(args if args is not None else raw_args, ensure_ascii=False))
            span.set_attribute("output.value", json.dumps(result, ensure_ascii=False)[:4000])
            if info:
                span.set_attribute("retrieval.info", json.dumps(info, ensure_ascii=False))
        return result, status, info
