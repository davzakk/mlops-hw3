import asyncio
import json
import os
import uuid

import httpx
import psycopg
import pytest
import pytest_asyncio

BASE_DB = os.environ.get("DATABASE_URL", "postgresql://nimbus:nimbus@127.0.0.1:5433/nimbus")
TEST_DB = BASE_DB.rsplit("/", 1)[0] + "/nimbus_test"
os.environ["DATABASE_URL"] = TEST_DB
os.environ["NIMBUS_TOKENS"] = "alice:tok-alice,anton:tok-anton,olga:tok-olga,boris:tok-boris"
os.environ["ADMIN_TOKEN"] = "tok-admin"
os.environ["NIMBUS_FAULTS"] = "1"
os.environ["APP_FAULTS"] = "1"
os.environ.pop("OTLP_ENDPOINT", None)
os.environ["TRACE_FILE"] = os.path.join(os.path.dirname(__file__), "..", "var", "traces", "test_spans.jsonl")

from nimbus import domain_service  # noqa: E402
from nimbus.api import create_app  # noqa: E402
from nimbus.config import ROOT, load_config  # noqa: E402
from nimbus.llm import ScriptedProvider  # noqa: E402


def pytest_configure(config):
    with psycopg.connect(BASE_DB.rsplit("/", 1)[0] + "/postgres", autocommit=True) as conn:
        conn.execute("drop database if exists nimbus_test with (force)")
        conn.execute("create database nimbus_test")
    import subprocess
    import sys
    subprocess.run([sys.executable, "-m", "nimbus.seed"], check=True, cwd=ROOT, env=os.environ.copy(),
                   capture_output=True)


@pytest.fixture
def cfg():
    c = load_config("baseline")
    c["llm"]["backoff_s"] = 0.05
    c["budget"]["deadline_s"] = 20
    return c


@pytest_asyncio.fixture
async def domain_app():
    async with domain_service.app.router.lifespan_context(domain_service.app):
        yield domain_service.app


class Harness:
    def __init__(self, app, provider, space):
        self.app, self.provider, self.space = app, provider, space
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app", timeout=30)

    def h(self, user):
        return {"Authorization": f"Bearer tok-{user}", "X-Space": self.space}

    async def conv(self, user="alice"):
        r = await self.http.post("/v1/conversations", headers=self.h(user))
        return r.json()["conversation_id"]

    async def say(self, cid, text, user="alice", key=None):
        body = {"text": text} | ({"idempotency_key": key} if key else {})
        r = await self.http.post(f"/v1/conversations/{cid}/messages", json=body, headers=self.h(user))
        return r.status_code, parse_sse(r.text) if r.status_code == 200 else r.json()

    async def sql(self, q, *args):
        async with self.app.state.ctx.pool.connection() as conn:
            cur = await conn.execute(q, args)
            return await cur.fetchall() if cur.description else []


def parse_sse(text):
    events = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        if "event" in lines:
            events.append((lines["event"], json.loads(lines["data"])))
    return events


def answer(events):
    return "".join(d["text"] for e, d in events if e == "delta")


def final(events):
    return [d for e, d in events if e in ("done", "error")][-1]


@pytest_asyncio.fixture
async def make(cfg, domain_app):
    made = []

    async def _make(script, config=None):
        provider = ScriptedProvider(script)
        app = create_app(config or cfg, provider, httpx.ASGITransport(app=domain_app))
        lc = app.router.lifespan_context(app)
        await lc.__aenter__()
        h = Harness(app, provider, f"test-{uuid.uuid4().hex[:10]}")
        made.append((h, lc))
        return h

    yield _make
    for h, lc in made:
        await h.http.aclose()
        await lc.__aexit__(None, None, None)


def say_text(text, usage=(100, 20)):
    return lambda messages, n: [{"text": text, "usage": usage}]
