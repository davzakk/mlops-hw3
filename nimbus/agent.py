import asyncio
import json
import re
import time

from opentelemetry.trace import Status, StatusCode

from nimbus import memory
from nimbus.knowledge import format_docs, search
from nimbus.llm import LLMError, PartialOutputError, estimate_tokens
from nimbus.tools import TOOL_SCHEMAS, ToolRunner
from nimbus.tracing import redact, tracer

# модель иногда ставит пробелы внутри скобок: [ sso v1 ]
CITE_RE = re.compile(r"\[\s*([a-z_]+)\s+v(\d+)\s*\]")


class LimitReached(Exception):
    pass


def cost_of(cfg, tin, tout):
    p = cfg["pricing"]
    return tin / 1e6 * p["input_per_mtok"] + tout / 1e6 * p["output_per_mtok"]


def fit_context(cfg, system, docs, mem, history, user_msg):
    """Если не влезаем в бюджет, режем по очереди: старую историю, память (оставляем 2 факта),
    фрагменты с конца. Системную подсказку, вопрос и первый фрагмент не трогаем никогда."""
    budget = cfg["budget"]["max_input_tokens"]
    dropped = {"history": 0, "memory": 0, "docs": 0}
    history = history[-cfg["budget"]["max_history_messages"]:]

    def build():
        ctx = format_docs(docs) + "\n\n" + memory.format_memory(mem)
        return [{"role": "system", "content": system}, {"role": "system", "content": ctx}, *history, user_msg]

    msgs = build()
    while estimate_tokens(msgs, TOOL_SCHEMAS) > budget:
        if history:
            history = history[2:]
            dropped["history"] += 2
        elif len(mem) > 2:
            mem = mem[:2]
            dropped["memory"] += 1
        elif len(docs) > 1:
            docs = docs[:-1]
            dropped["docs"] += 1
        else:
            break
        msgs = build()
    return msgs, docs, mem, dropped


class Accounting:
    def __init__(self):
        self.llm_calls = self.retries = self.tokens_in = self.tokens_out = self.tool_calls = 0
        self.cost = 0.0
        self.estimated = False
        self.llm_ttft = []
        self.llm_durations = []


async def run_request(ctx, who, conversation_id, request_id, text, emit):
    """Основной цикл агента. emit(event, data) шлёт события клиенту.
    Возвращает (status, reason, answer, meta)."""
    cfg = ctx.cfg
    b = cfg["budget"]
    t_start = time.monotonic()
    deadline = t_start + b["deadline_s"]
    acc = Accounting()
    state = {"answer": "", "ttft_ms": None}
    meta = {"config_version": cfg["version"], "config_hash": cfg["hash"], "prompt_version": cfg["prompt"]["version"],
            "tools_version": cfg["tools_version"], "index_version": cfg["rag"]["index_version"],
            "code_version": cfg["code_version"], "model": cfg["llm"]["model"]}
    tr = tracer()

    async def on_text(piece):
        if piece and state["ttft_ms"] is None and piece.strip():
            state["ttft_ms"] = int((time.monotonic() - t_start) * 1000)
            state["root"].add_event("response.first_text", {"ttft_ms": state["ttft_ms"]})
        state["answer"] += piece
        await emit("delta", {"text": piece})

    with tr.start_as_current_span("agent.request") as root:
        state["root"] = root
        root.set_attribute("openinference.span.kind", "AGENT")
        root.set_attribute("request.id", str(request_id))
        root.set_attribute("conversation.id", str(conversation_id))
        root.set_attribute("user.id", who["user_id"])
        root.set_attribute("tenant.id", who["tenant_id"])
        root.set_attribute("space", who["space"])
        root.set_attribute("input.value", text)
        for k, v in meta.items():
            root.set_attribute(f"config.{k}", v)
        meta["trace_id"] = format(root.get_span_context().trace_id, "032x")
        status, reason = "completed", None
        try:
            with tr.start_as_current_span("history.load") as sp:
                async with ctx.pool.connection() as conn:
                    rows = await (await conn.execute(
                        "select role, content from app.messages where conversation_id=%s order by id desc limit %s",
                        (conversation_id, b["max_history_messages"]))).fetchall()
                history = [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]
                sp.set_attribute("history.messages", len(history))

            await emit("status", {"stage": "memory"})
            with tr.start_as_current_span("memory.recall") as sp:
                sp.set_attribute("openinference.span.kind", "RETRIEVER")
                mem, mem_info = await memory.recall(ctx.pool, cfg, who, text)
                sp.set_attribute("memory.info", json.dumps(mem_info, ensure_ascii=False))
            meta["memory"] = mem_info

            await emit("status", {"stage": "retrieval"})
            with tr.start_as_current_span("rag.search") as sp:
                sp.set_attribute("openinference.span.kind", "RETRIEVER")
                sp.set_attribute("input.value", text)
                try:
                    docs, rag_info = await search(ctx.pool, cfg, text, who)
                except Exception as e:
                    # векторка лежит - отвечаем без документов и предупреждаем пользователя
                    docs, rag_info = [], {"error": type(e).__name__, "detail": str(e)[:200]}
                    sp.set_status(Status(StatusCode.ERROR, "retrieval failed"))
                    await emit("status", {"stage": "retrieval", "degraded": True})
                sp.set_attribute("retrieval.info", json.dumps(rag_info, ensure_ascii=False))
                for i, r in enumerate(rag_info.get("results", [])):
                    sp.set_attribute(f"retrieval.documents.{i}.document.id", r["chunk_id"])
                    sp.set_attribute(f"retrieval.documents.{i}.document.score", r["score"])
            meta["retrieval"] = rag_info

            system = cfg["prompt"]["text"].format(user_id=who["user_id"], tenant_id=who["tenant_id"], role=who["role"])
            if "error" in rag_info:
                system += "\n\nВНИМАНИЕ: поиск по документации сейчас недоступен. Не отвечай о правилах сервиса по памяти, " \
                          "сообщи о временной недоступности и предложи повторить позже или подготовить обращение."
            msgs, docs, mem, dropped = fit_context(cfg, system, docs, mem, history, {"role": "user", "content": text})
            meta["context"] = {"docs": [f"{d['document_id']}:v{d['version']}" for d in docs],
                               "memory_keys": [m["key"] for m in mem], "history_messages": len(msgs) - 3,
                               "dropped": dropped, "estimated_input_tokens": estimate_tokens(msgs, TOOL_SCHEMAS)}

            runner = ToolRunner(ctx, who, request_id, conversation_id)
            step = 0
            while True:
                if step >= b["max_llm_calls"]:
                    raise LimitReached("max_llm_calls")
                last = step == b["max_llm_calls"] - 1
                if estimate_tokens(msgs, TOOL_SCHEMAS) > b["max_input_tokens"] * 1.5:
                    raise LimitReached("max_input_tokens")
                step += 1
                await emit("status", {"stage": "llm", "step": step})
                with tr.start_as_current_span("llm.call") as sp:
                    sp.set_attribute("openinference.span.kind", "LLM")
                    sp.set_attribute("llm.model_name", cfg["llm"]["model"])
                    sp.set_attribute("llm.prompt_version", cfg["prompt"]["version"])
                    sp.set_attribute("llm.invocation_parameters", json.dumps(
                        {k: cfg["llm"][k] for k in ("temperature", "top_p", "seed", "max_output_tokens", "reasoning_effort")}))
                    sp.set_attribute("llm.step", step)
                    sp.set_attribute("llm.tools_offered", not last)
                    sp.set_attribute("input.value", redact(json.dumps(msgs, ensure_ascii=False))[:20000])
                    meta["last_llm_input"] = json.loads(redact(json.dumps(msgs, ensure_ascii=False)))
                    try:
                        res = await ctx.llm.call(msgs, None if last else TOOL_SCHEMAS, on_text, deadline, sp)
                    except (LLMError, PartialOutputError) as e:
                        acc.llm_calls += 1
                        errs = getattr(e, "errors", None) or getattr(getattr(e, "cause", None), "errors", None) or []
                        acc.retries += max(0, len(errs) - 1) if errs else 0
                        sp.set_status(Status(StatusCode.ERROR, str(e)[:200]))
                        raise
                    acc.llm_calls += 1
                    acc.retries += res["attempts"] - 1
                    u = res["usage"] or {}
                    tin, tout = u.get("prompt_tokens"), u.get("completion_tokens")
                    if tin is None:
                        acc.estimated = True
                        tin, tout = estimate_tokens(msgs, TOOL_SCHEMAS), len(res["text"]) // 3
                    acc.tokens_in += tin
                    acc.tokens_out += tout
                    c = cost_of(cfg, tin, tout)
                    acc.cost += c
                    acc.llm_ttft.append(res["ttft_s"])
                    acc.llm_durations.append(res["duration_s"])
                    sp.set_attribute("llm.token_count.prompt", tin)
                    sp.set_attribute("llm.token_count.completion", tout)
                    sp.set_attribute("llm.token_count.total", tin + tout)
                    sp.set_attribute("llm.tokens_estimated", u == {})
                    sp.set_attribute("llm.cost_usd", round(c, 8))
                    sp.set_attribute("llm.attempts", res["attempts"])
                    sp.set_attribute("llm.ttft_ms", int(res["ttft_s"] * 1000) if res["ttft_s"] is not None else -1)
                    sp.set_attribute("llm.queue_ms", int(res["queue_s"] * 1000))
                    sp.set_attribute("llm.finish_reason", str(res["finish_reason"]))
                    sp.set_attribute("output.value", json.dumps({"text": res["text"], "tool_calls": res["tool_calls"]},
                                                                ensure_ascii=False)[:8000])
                if not res["tool_calls"]:
                    if last and not res["text"].strip():
                        raise LimitReached("max_llm_calls")
                    break
                if last:
                    raise LimitReached("max_llm_calls")
                msgs.append({"role": "assistant", "content": res["text"] or None, "tool_calls": [
                    {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}}
                    for c in res["tool_calls"]]})
                for call in res["tool_calls"]:
                    acc.tool_calls += 1
                    if acc.tool_calls > b["max_tool_calls"]:
                        raise LimitReached("max_tool_calls")
                    await emit("status", {"stage": "tool", "name": call["name"]})
                    with tr.start_as_current_span(f"tool.{call['name']}") as sp:
                        sp.set_attribute("openinference.span.kind", "TOOL")
                        sp.set_attribute("tool.name", call["name"])
                        result, tstatus, _ = await asyncio.wait_for(
                            runner.call(step, call["name"], call["arguments"], sp), timeout=b["tool_timeout_s"] * 3)
                    await emit("tool", {"name": call["name"], "status": tstatus})
                    if tstatus == "duplicate" and runner.seen and max(runner.seen.values()) > b["max_repeat_calls"] + 1:
                        raise LimitReached("repeated_tool_calls")
                    if call["name"] == "create_ticket" and tstatus == "ok":
                        await emit("proposal", result)
                        meta.setdefault("proposals", []).append(result["proposal_id"])
                    msgs.append({"role": "tool", "tool_call_id": call["id"],
                                 "content": json.dumps(result, ensure_ascii=False)})
            if not state["answer"].strip():
                status, reason = "failed", "empty_answer"
        except LimitReached as e:
            status, reason = "limit", str(e)
        except PartialOutputError as e:
            status, reason = "failed", f"llm_{e.cause.kind}_after_partial_output"
        except LLMError as e:
            status, reason = "failed", f"llm_{e.kind}"
            if e.kind == "rate_limit" and "per day" in (e.detail or ""):
                reason = "llm_rate_limit_daily"
        except asyncio.TimeoutError:
            status, reason = "failed", "tool_timeout"
        except asyncio.CancelledError:
            status, reason = "cancelled", "client_disconnected_or_cancelled"
            root.set_attribute("request.status", status)
            meta.update(_acc_meta(acc, t_start, state))
            await finish(ctx, request_id, conversation_id, text, status, reason, state, acc, meta, t_start)
            raise
        if time.monotonic() > deadline and status == "completed":
            status, reason = "failed", "deadline"
        root.set_attribute("request.status", status)
        if reason:
            root.set_attribute("request.reason", reason)
        root.set_attribute("output.value", state["answer"][:4000])
        root.set_attribute("llm.token_count.total", acc.tokens_in + acc.tokens_out)
        root.set_attribute("request.ttft_ms", state["ttft_ms"] or -1)
        root.set_attribute("request.llm_calls", acc.llm_calls)
        root.set_attribute("request.cost_usd", round(acc.cost, 8))
        if status != "completed":
            root.set_status(Status(StatusCode.ERROR, reason or status))
        meta.update(_acc_meta(acc, t_start, state))
        meta["citations"] = sorted({f"{d}:v{v}" for d, v in CITE_RE.findall(state["answer"])})
        with tr.start_as_current_span("request.persist"):
            await finish(ctx, request_id, conversation_id, text, status, reason, state, acc, meta, t_start)
        return status, reason, state["answer"], meta


def _acc_meta(acc, t_start, state):
    return {"llm_ttft_ms": [int(x * 1000) if x is not None else None for x in acc.llm_ttft],
            "llm_duration_ms": [int(x * 1000) for x in acc.llm_durations],
            "tokens_estimated": acc.estimated}


async def finish(ctx, request_id, conversation_id, text, status, reason, state, acc, meta, t_start):
    total_ms = int((time.monotonic() - t_start) * 1000)
    completed = status == "completed"
    async with ctx.pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(
                "update app.requests set status=%s, reason=%s, finished_at=now(), ttft_ms=%s, total_ms=%s, llm_calls=%s,"
                " llm_retries=%s, tokens_in=%s, tokens_out=%s, cost_usd=%s, tool_calls=%s, answer=%s, partial_text=%s,"
                " trace_id=%s, meta=%s where id=%s",
                (status, reason, state["ttft_ms"], total_ms, acc.llm_calls, acc.retries, acc.tokens_in, acc.tokens_out,
                 acc.cost, acc.tool_calls, state["answer"] if completed else None,
                 None if completed else state["answer"] or None, meta.get("trace_id"),
                 json.dumps(meta, ensure_ascii=False, default=str), request_id))
            # в историю попадает только завершённый ответ
            if completed:
                await conn.execute("insert into app.messages (conversation_id, request_id, role, content) values"
                                   " (%s,%s,'user',%s), (%s,%s,'assistant',%s)",
                                   (conversation_id, request_id, text, conversation_id, request_id, state["answer"]))
