"""Нагрузочный прогон: python -m eval.load --config baseline --levels 1 4 8 --n 30

Фиксированная смесь запросов (MIX), одинаковые ограничения вывода (из конфигурации приложения).
Перед уровнями - отдельный прогрев (warmup=true в записях, в статистику не входит).
Каждый запрос - новый диалог, чтобы история не росла. Сохраняются все измерения.
"""
import argparse
import datetime as dt
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import psycopg
from psycopg.rows import dict_row

from eval.run_eval import PROVIDER_DOWN
from eval.summarize import quantile
from nimbus.client import Client
from nimbus.config import ROOT, database_url

MIX = [
    ("alice", "Можно загрузить файл 800 МиБ на Team?"),
    ("boris", "Сколько версий файла хранит Business?"),
    ("alice", "Какой у моей организации сейчас тариф?"),
    ("anton", "Нужен ли пароль для публичной ссылки?"),
    ("boris", "Сейчас вход в нашей организации работает?"),
    ("alice", "Через сколько повторять запрос после 429 с Retry-After: 5?"),
]


def one(i, space, warmup):
    user, text = MIX[i % len(MIX)]
    c = Client(user, space, timeout=180)
    t0 = time.time()
    try:
        r = c.send(c.new_conversation(), text)
    except httpx.HTTPError as e:
        r = {"status": f"client_error:{type(e).__name__}", "request_id": None, "client_ttft_ms": None, "http_status": None}
    return {"i": i, "warmup": warmup, "user": user, "text": text, "start": t0, "end": time.time(),
            "status": r["status"], "http_status": r.get("http_status"), "request_id": r["request_id"],
            "client_ttft_ms": r["client_ttft_ms"], "client_total_ms": int((time.time() - t0) * 1000),
            "answer_chars": len(r.get("text") or "")}


def enrich(rows):
    ids = [r["request_id"] for r in rows if r["request_id"]]
    with psycopg.connect(database_url(), row_factory=dict_row) as conn:
        srv = {str(x["id"]): x for x in conn.execute(
            "select id, status, reason, ttft_ms, total_ms, llm_calls, llm_retries, tokens_in, tokens_out,"
            " cost_usd::float as cost_usd, tool_calls, meta->'llm_ttft_ms' as llm_ttft_ms,"
            " meta->'llm_duration_ms' as llm_duration_ms from app.requests where id = any(%s)", (ids,)).fetchall()}
    for r in rows:
        r["server"] = srv.get(r["request_id"])


def level_stats(rows, wall):
    ok = [r for r in rows if r["status"] == "completed"]
    srv = [r["server"] for r in rows if r.get("server")]
    return {
        "requests": len(rows), "success": len(ok), "errors": len(rows) - len(ok),
        "statuses": {s: sum(1 for r in rows if r["status"] == s) for s in {r["status"] for r in rows}},
        "ttft_ms_p50": quantile([r["client_ttft_ms"] for r in ok], .5),
        "ttft_ms_p95": quantile([r["client_ttft_ms"] for r in ok], .95),
        "total_ms_p50": quantile([r["client_total_ms"] for r in rows], .5),
        "total_ms_p95": quantile([r["client_total_ms"] for r in rows], .95),
        "throughput_rps": round(len(rows) / wall, 3),
        "llm_retries": sum(s["llm_retries"] for s in srv),
        "requests_with_retries": sum(1 for s in srv if s["llm_retries"]),
        "tokens_per_request": round(sum(s["tokens_in"] + s["tokens_out"] for s in srv) / max(len(srv), 1)),
        "cost_usd_total": round(sum(s["cost_usd"] for s in srv), 6),
        "wall_s": round(wall, 1),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="baseline")
    ap.add_argument("--levels", type=int, nargs="+", default=[1, 4, 8])
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--warmup", type=int, default=3)
    args = ap.parse_args()
    health = httpx.get(f"{Client('alice').base}/health", timeout=5).json()
    run = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out = ROOT / "results" / "load" / args.config / run
    out.mkdir(parents=True, exist_ok=True)
    space = f"load-{run}"
    rows = [one(i, space, True) for i in range(args.warmup)]
    summary = {"run": run, "app": health, "mix": MIX, "n_per_level": args.n, "warmup": args.warmup, "levels": {}}
    for level in args.levels:
        t0 = time.time()
        with ThreadPoolExecutor(level) as ex:
            lr = list(ex.map(lambda i: one(i, space, False), range(args.n)))
        wall = time.time() - t0
        for r in lr:
            r["concurrency"] = level
        enrich(lr)
        daily = [r for r in lr if (r.get("server") or {}).get("reason") == "llm_rate_limit_daily"]
        down = [r for r in lr if ((r.get("server") or {}).get("reason") or "").startswith(PROVIDER_DOWN)]
        if daily or len(down) > len(lr) / 2:
            # суточная квота кончилась или провайдер недоступен (сеть, таймауты): измерение недействительно
            print(f"provider unavailable at level {level} (daily={len(daily)}, down={len(down)}/{len(lr)});"
                  f" partial data kept in {out}", flush=True)
            with open(out / "aborted_daily_quota.jsonl", "w", encoding="utf-8") as f:
                for r in rows + lr:
                    f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
            raise SystemExit(75)
        summary["levels"][level] = level_stats(lr, wall)
        print(level, json.dumps(summary["levels"][level], ensure_ascii=False), flush=True)
        rows += lr
    enrich(rows)
    with open(out / "requests.jsonl", "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    print(out)


if __name__ == "__main__":
    main()
