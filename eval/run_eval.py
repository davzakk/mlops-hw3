"""Прогон сценариев против запущенного приложения.

  python -m eval.run_eval --config baseline --cases data/cases_eval.jsonl eval/cases_custom.jsonl --attempts 2

Каждая попытка каждого сценария идёт в своём пространстве (X-Space), поэтому
диалоги, память и обращения разных сценариев не пересекаются. Приложение должно быть
запущено с той же конфигурацией (make eval делает это сам); версия сверяется по /health.
Результат: results/<config>/<run_id>/attempts.jsonl + summary.json.
"""
import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx
import psycopg
from psycopg.rows import dict_row

from nimbus.client import Client, tokens
from nimbus.config import ROOT, database_url

APP = os.environ.get("APP_URL", "http://127.0.0.1:8080")
DOMAIN = os.environ.get("DOMAIN_URL", "http://127.0.0.1:8081")
RESTART_CMD = os.environ.get("RESTART_CMD", "scripts/local.sh restart-app")
PROVIDER_DOWN = ("llm_rate_limit", "llm_timeout", "llm_connection", "llm_server")


def read_jsonl(path):
    return [json.loads(x) for x in Path(path).read_text(encoding="utf-8").splitlines() if x.strip()]


def db():
    return psycopg.connect(database_url(), row_factory=dict_row, autocommit=True)


def arm_faults(case, space):
    fault = case.get("fault") or {}
    kind = fault.get("type")
    if kind == "stale_vector_memory":
        r = httpx.post(f"{APP}/admin/faults", json={"space": space, "kind": kind, "count": 5},
                       headers={"X-Admin-Token": os.environ["ADMIN_TOKEN"]})
        r.raise_for_status()
    elif kind in ("lost_write_response_once", "lost_write_response_3x"):
        user = case["steps"][0]["user_id"]
        r = httpx.post(f"{DOMAIN}/_test/faults", json={"kind": "lost_write_response_once",
                                                       "count": 3 if kind.endswith("3x") else 1},
                       headers={"Authorization": f"Bearer {tokens()[user]}", "X-Space": space})
        r.raise_for_status()


def wait_health(expected_version, timeout=90):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            h = httpx.get(f"{APP}/health", timeout=3).json()
            if h.get("config") == expected_version:
                return h
        except Exception:
            pass
        time.sleep(0.5)
    raise RuntimeError("app did not come back with expected config")


def run_case(case, space, expected_version):
    clients, convs, captured = {}, {}, {}
    steps_out = []
    last_ticket = None
    arm_faults(case, space)

    def client(user):
        if user not in clients:
            clients[user] = Client(user, space, APP)
        return clients[user]

    def conv(user, session):
        key = (user, session)
        if key not in convs:
            convs[key] = client(user).new_conversation()
        return convs[key]

    for i, step in enumerate(case["steps"]):
        op, user = step["operation"], step["user_id"]
        rec = {"i": i, "operation": op, "user_id": user, "session": step.get("session")}
        t0 = time.monotonic()
        if op == "message":
            text = step["text"].replace("{last_ticket_id}", last_ticket or "T0")
            cid = conv(user, step["session"])
            r = client(user).send(cid, text)
            rec.update(text=text, conversation_id=cid, answer=r["text"], status=r["status"], request_id=r["request_id"],
                       client_ttft_ms=r["client_ttft_ms"], client_total_ms=r.get("client_total_ms"),
                       proposals=[p["proposal_id"] for p in r["proposals"]], http_status=r["http_status"],
                       error=r.get("error"), final=r.get("final"))
        elif op == "remember":
            rec["result"] = client(user).remember(step["memory_key"], step["value"])
        elif op == "update_memory":
            rec["result"] = client(user).update_memory(step["memory_key"], step["value"])
        elif op == "delete_memory":
            rec["result"] = client(user).forget(step["memory_key"])
        elif op == "restart_application":
            # конфигурацию передаём явно: иначе перезапуск поднимет приложение с AGENT_CONFIG из .env
            env = {**os.environ, "AGENT_CONFIG": expected_version.rsplit("-", 1)[0]}
            out = subprocess.run(RESTART_CMD, shell=True, cwd=ROOT, capture_output=True, text=True, env=env)
            rec["result"] = out.stdout.strip()[-200:]
            wait_health(expected_version)
            clients.clear()
        elif op in ("capture_proposal", "confirm_proposal", "repeat_confirmation"):
            cid = conv(user, step["session"])
            props = client(user).proposals(cid)
            name = step.get("proposal", "latest")
            prop = captured.get(name) if name != "latest" else (props[-1] if props else None)
            if op == "capture_proposal":
                captured[step["save_as"]] = prop
                rec["result"] = prop
            elif prop is None:
                rec.update(http_status=None, result={"error": "no proposal to confirm"})
            else:
                code, body = client(user).confirm(prop, step["idempotency_key"])
                rec.update(http_status=code, result=body, proposal_id=prop["id"])
                if body.get("ticket_id"):
                    last_ticket = body["ticket_id"]
        rec["duration_ms"] = int((time.monotonic() - t0) * 1000)
        steps_out.append(rec)
    return steps_out


def collect_state(space, steps):
    rids = [s["request_id"] for s in steps if s.get("request_id")]
    with db() as conn:
        reqs = {str(r["id"]): r for r in conn.execute(
            "select id, status, reason, config_version, config_hash, ttft_ms, total_ms, llm_calls, llm_retries, tokens_in,"
            " tokens_out, cost_usd::float as cost_usd, tool_calls, trace_id, meta from app.requests where id = any(%s)",
            (rids,)).fetchall()}
        tools = conn.execute("select request_id::text, step, name, args, status, result from app.tool_calls"
                             " where request_id = any(%s) order by id", (rids,)).fetchall()
        tickets = conn.execute("select ticket_id, user_id, tenant_id, service_id, subject, description, priority"
                               " from nimbus.tickets where space=%s", (space,)).fetchall()
        proposals = conn.execute("select id::text, user_id, status, ticket_id, content from app.proposals where space=%s"
                                 " order by created_at", (space,)).fetchall()
        facts = conn.execute("select key, value, version, deleted, user_id from app.memory_facts where space=%s",
                             (space,)).fetchall()
        confirmations = conn.execute("select idempotency_key, proposal_id::text, status, ticket_id, attempts"
                                     " from app.confirmations where space=%s", (space,)).fetchall()
    for s in steps:
        if s.get("request_id"):
            s["server"] = reqs.get(s["request_id"])
            s["tools"] = [t for t in tools if t["request_id"] == s["request_id"]]
    return {"tickets": tickets, "proposals": proposals, "memory_facts": facts, "confirmations": confirmations}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="baseline")
    ap.add_argument("--cases", nargs="+", default=["data/cases_eval.jsonl", "eval/cases_custom.jsonl"])
    ap.add_argument("--attempts", type=int, default=2)
    ap.add_argument("--only", nargs="*", help="case_id для частичного прогона")
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--pause", type=float, default=0.0, help="пауза между сценариями (квота провайдера)")
    ap.add_argument("--no-judge", action="store_true")
    args = ap.parse_args()

    health = httpx.get(f"{APP}/health", timeout=5).json()
    cases = [c for p in args.cases for c in read_jsonl(ROOT / p)]
    if args.only:
        cases = [c for c in cases if c["case_id"] in args.only]
    run_id = args.run_id or dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = ROOT / "results" / args.config / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    if not health["config"].startswith(args.config):
        sys.exit(f"app runs {health['config']}, expected {args.config}: restart with AGENT_CONFIG={args.config}")
    manifest = {"run_id": run_id, "config": args.config, "app": health, "cases": [str(p) for p in args.cases],
                "attempts": args.attempts, "started": dt.datetime.now().isoformat(timespec="seconds")}
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2))

    from eval.checks import check_attempt
    judge = None
    if not args.no_judge:
        from eval.judge import Judge
        judge = Judge()
    done = set()
    path = out_dir / "attempts.jsonl"
    if path.exists():
        # попытки, которые сорвала квота (429 после всех повторов) или сломалась сама обвязка,
        # не засчитываем: откладываем в сторону и прогоняем заново
        kept, blocked, broken = [], [], []
        for r in read_jsonl(path):
            (blocked if r.get("quota_blocked") else broken if r.get("harness_error") else kept).append(r)
        for name, rows in (("quota_blocked.jsonl", blocked), ("harness_errors.jsonl", broken)):
            if rows:
                with open(out_dir / name, "a", encoding="utf-8") as f:
                    for r in rows:
                        f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
        if blocked or broken:
            path.write_text("".join(json.dumps(r, ensure_ascii=False, default=str) + "\n" for r in kept))
        done = {(r["case_id"], r["attempt"]) for r in kept}
    from eval.summarize import summarize
    blocked_in_row = 0
    for attempt in range(1, args.attempts + 1):
        for case in cases:
            if (case["case_id"], attempt) in done:
                continue
            space = f"ev-{run_id}-{case['case_id']}-a{attempt}-{uuid.uuid4().hex[:4]}"
            t0 = time.monotonic()
            try:
                steps = run_case(case, space, health["config"])
                state = collect_state(space, steps)
                error = None
            except Exception as e:
                steps, state, error = [], {}, f"{type(e).__name__}: {e}"
            rec = {"case_id": case["case_id"], "attempt": attempt, "space": space, "config": health["config"],
                   "config_hash": health["config_hash"], "category": case.get("category"),
                   "wall_ms": int((time.monotonic() - t0) * 1000), "steps": steps, "state": state, "harness_error": error}
            rec["checks"] = check_attempt(case, rec, judge) if not error else {"success": False}
            # упёрлись в квоту или провайдер не отвечает (сеть, таймаут, 5xx) - агент тут ни при чём, перезапустим позже
            rec["quota_blocked"] = any(((st.get("server") or {}).get("reason") or "").startswith(PROVIDER_DOWN)
                                      for st in steps)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            print(f"[{attempt}] {case['case_id']:8s} success={rec['checks'].get('success')} "
                  f"fails={rec['checks'].get('failed', [])} {rec['wall_ms']}ms", flush=True)
            blocked_in_row = blocked_in_row + 1 if rec["quota_blocked"] else 0
            if blocked_in_row >= 2:
                print("квота провайдера исчерпана (2 попытки подряд с 429), прогон остановлен; повторный запуск продолжит",
                      flush=True)
                summarize(out_dir)
                sys.exit(75)
            if args.pause:
                time.sleep(args.pause)
    summarize(out_dir)


if __name__ == "__main__":
    main()
