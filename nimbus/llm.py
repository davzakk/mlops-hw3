import asyncio
import json
import os
import time

import openai


class LLMError(Exception):
    def __init__(self, kind, detail="", retry_after=None, status=None):
        super().__init__(f"{kind}: {detail}")
        self.kind, self.detail, self.retry_after, self.status = kind, detail, retry_after, status

    @property
    def retryable(self):
        return self.kind in ("rate_limit", "server", "timeout", "connection")


class PartialOutputError(Exception):
    """Ошибка после того, как часть текста уже ушла пользователю: повтор нельзя склеивать."""

    def __init__(self, cause, text):
        super().__init__(str(cause))
        self.cause, self.text = cause, text


def estimate_tokens(messages, tools=None):
    n = sum(len(m.get("content") or "") + len(json.dumps(m.get("tool_calls") or "")) for m in messages)
    if tools:
        n += len(json.dumps(tools, ensure_ascii=False))
    return n // 3 + 4 * len(messages)


class OpenAICompatProvider:
    def __init__(self, cfg):
        llm = cfg["llm"]
        self.cfg = llm
        self.client = openai.AsyncOpenAI(base_url=llm["base_url"], api_key=os.environ.get(llm["api_key_env"], "missing"),
                                         max_retries=0, timeout=llm["timeout_s"])

    async def once(self, messages, tools, on_text, on_first_token):
        llm = self.cfg
        kwargs = dict(model=llm["model"], messages=messages, temperature=llm["temperature"], top_p=llm["top_p"],
                      seed=llm["seed"], max_tokens=llm["max_output_tokens"], stream=True,
                      stream_options={"include_usage": True})
        if tools:
            kwargs.update(tools=tools, tool_choice="auto")
        if llm.get("reasoning_effort"):
            kwargs["extra_body"] = {"reasoning_effort": llm["reasoning_effort"]}
        try:
            stream = await self.client.chat.completions.create(**kwargs)
            text, calls, usage, finish, model = "", {}, None, None, llm["model"]
            first = False
            async for chunk in stream:
                u = getattr(chunk, "usage", None) or (getattr(chunk, "x_groq", None) or {}).get("usage")
                if u:
                    usage = u if isinstance(u, dict) else u.model_dump()
                if not chunk.choices:
                    continue
                ch = chunk.choices[0]
                model = chunk.model or model
                d = ch.delta
                if not first and (d.content or d.tool_calls or getattr(d, "reasoning", None)):
                    first = True
                    on_first_token()
                if d.content:
                    text += d.content
                    await on_text(d.content)
                for tc in d.tool_calls or []:
                    slot = calls.setdefault(tc.index, {"id": None, "name": "", "arguments": ""})
                    if tc.id:
                        slot["id"] = tc.id
                    if tc.function and tc.function.name:
                        slot["name"] += tc.function.name
                    if tc.function and tc.function.arguments:
                        slot["arguments"] += tc.function.arguments
                if ch.finish_reason:
                    finish = ch.finish_reason
        except openai.RateLimitError as e:
            ra = e.response.headers.get("retry-after") if e.response is not None else None
            raise LLMError("rate_limit", str(e)[:200], float(ra) if ra else None, 429)
        except openai.APITimeoutError as e:
            raise LLMError("timeout", str(e)[:200])
        except openai.APIConnectionError as e:
            raise LLMError("connection", str(e)[:200])
        except openai.BadRequestError as e:
            # Groq отдаёт 400 tool_use_failed, если модель сгенерировала негодный вызов
            raise LLMError("bad_tool_call" if "tool" in str(e) else "bad_request", str(e)[:300], status=400)
        except openai.APIStatusError as e:
            raise LLMError("server" if e.status_code >= 500 else "client", str(e)[:200], status=e.status_code)
        tool_calls = [dict(c, id=c["id"] or f"call_{i}") for i, c in sorted(calls.items())]
        return {"text": text, "tool_calls": tool_calls, "usage": usage, "finish_reason": finish, "model": model}


class LLMClient:
    """Повторы с общим сроком запроса; провайдер может быть настоящим или имитатором."""

    def __init__(self, cfg, provider=None):
        self.cfg = cfg
        self.provider = provider or OpenAICompatProvider(cfg)
        self.sem = asyncio.Semaphore(cfg["llm"]["concurrency"])

    async def call(self, messages, tools, on_text, deadline, span=None):
        llm = self.cfg["llm"]
        attempts, errors = 0, []
        t_start = time.monotonic()
        async with self.sem:
            t_acquired = time.monotonic()
            while True:
                attempts += 1
                state = {"emitted": "", "ttft": None}
                t0 = time.monotonic()

                async def on_text_wrapped(piece):
                    state["emitted"] += piece
                    await on_text(piece)

                def on_first():
                    state["ttft"] = time.monotonic() - t0

                remaining = deadline - time.monotonic()
                if remaining <= 0.5:
                    raise LLMError("deadline", "request deadline exceeded before LLM call")
                try:
                    res = await asyncio.wait_for(self.provider.once(messages, tools, on_text_wrapped, on_first),
                                                 timeout=min(llm["timeout_s"], remaining))
                except asyncio.TimeoutError:
                    err = LLMError("timeout", "LLM call timed out")
                except LLMError as e:
                    err = e
                else:
                    res.update(attempts=attempts, errors=errors, ttft_s=state["ttft"],
                               duration_s=time.monotonic() - t0, queue_s=t_acquired - t_start)
                    return res
                errors.append({"kind": err.kind, "status": err.status, "retry_after": err.retry_after})
                if span is not None:
                    span.add_event("llm.error", {"kind": err.kind, "attempt": attempts})
                if state["emitted"]:
                    raise PartialOutputError(err, state["emitted"])
                if not err.retryable or attempts > llm["retries"]:
                    err.attempts = attempts
                    err.errors = errors
                    raise err
                wait = err.retry_after if err.retry_after is not None else llm["backoff_s"] * (2 ** (attempts - 1))
                if time.monotonic() + wait > deadline - 1:
                    err.attempts = attempts
                    err.errors = errors
                    raise err
                await asyncio.sleep(wait)


class ScriptedProvider:
    """Управляемый имитатор модели для тестов: script(messages, call_no) -> список действий.
    Действия: {"text": ...}, {"tool": name, "args": {...} | "raw": "..."}, {"error": kind, "retry_after": s},
    {"sleep": s}, {"usage": (in, out)}."""

    def __init__(self, script):
        self.script = script
        self.calls = 0
        self.seen_messages = []

    async def once(self, messages, tools, on_text, on_first_token):
        self.calls += 1
        self.seen_messages.append(json.loads(json.dumps(messages, ensure_ascii=False, default=str)))
        actions = self.script(messages, self.calls)
        text, calls, usage = "", [], None
        first = False
        for a in actions:
            if "sleep" in a:
                await asyncio.sleep(a["sleep"])
            if "error" in a:
                raise LLMError(a["error"], "scripted", a.get("retry_after"),
                               {"rate_limit": 429, "server": 503}.get(a["error"]))
            if not first and ("text" in a or "tool" in a):
                first = True
                on_first_token()
            if "text" in a:
                for piece in a["text"].split(" "):
                    piece = piece + " "
                    text += piece
                    await on_text(piece)
                    await asyncio.sleep(a.get("delay", 0))
            if "tool" in a:
                raw = a.get("raw") if "raw" in a else json.dumps(a.get("args", {}), ensure_ascii=False)
                calls.append({"id": f"call_{len(calls)}", "name": a["tool"], "arguments": raw})
            if "usage" in a:
                usage = {"prompt_tokens": a["usage"][0], "completion_tokens": a["usage"][1]}
        return {"text": text, "tool_calls": calls, "usage": usage, "finish_reason": "tool_calls" if calls else "stop",
                "model": "scripted-mock"}
