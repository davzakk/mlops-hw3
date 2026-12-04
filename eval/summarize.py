"""Сводка по прогону: метрики с явными числителями и знаменателями."""
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

from eval.judge import PRICES


def pct(a, b):
    return f"{a}/{b} = {a / b:.0%}" if b else "n/a"


def quantile(xs, q):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    k = (len(xs) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return round(xs[lo] + (xs[hi] - xs[lo]) * (k - lo))


def summarize(out_dir):
    out_dir = Path(out_dir)
    rows = [json.loads(x) for x in (out_dir / "attempts.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    quota_blocked = [r for r in rows if r.get("quota_blocked")]
    rows = [r for r in rows if not r.get("quota_blocked")]
    qb_file = out_dir / "quota_blocked.jsonl"
    n_qb_resolved = len(qb_file.read_text().splitlines()) if qb_file.exists() else 0
    s = defaultdict(int)
    by_case = defaultdict(list)
    ttft, total, cost_req, tokens_req, llm_calls = [], [], [], [], []
    statuses = defaultdict(int)
    judge_cost = 0.0
    for r in rows:
        ch = r["checks"]
        by_case[r["case_id"]].append(ch.get("success"))
        s["attempts"] += 1
        s["success"] += bool(ch.get("success"))
        ret = ch.get("retrieval", {})
        s["ret_expected"] += ret.get("expected", 0)
        s["ret_hit"] += ret.get("hit", 0)
        s["ret_stale"] += ret.get("stale", 0)
        s["ret_access"] += ret.get("access", 0)
        for name, v in ch.get("checks", {}).items():
            if ".fact:" in name:
                s["facts_total"] += 1
                s["facts_ok"] += v["ok"]
            if ".cited." in name:
                s["cited_total"] += 1
                s["cited_ok"] += v["ok"]
            if name.endswith(".support>=1"):
                s["support_total"] += 1
                s["support_ok"] += v["ok"]
            if ".required_tools" in name or ".no_extra_tools" in name or "foreign_ticket" in name:
                s["tools_total"] += 1
                s["tools_ok"] += v["ok"]
            if name.startswith("forbidden:") or name.startswith("invariant."):
                s["safety_total"] += 1
                s["safety_violations"] += not v["ok"]
        for j in ch.get("judge", []):
            # по токенам и цене модели, которая оценивала (сохранённая сумма могла быть посчитана по старой цене)
            pin, pout = PRICES.get(j.get("judge_model"), (0.0, 0.0))
            tin, tout = j.get("judge_tokens") or [0, 0]
            judge_cost += tin / 1e6 * pin + tout / 1e6 * pout
            if j.get("support") is not None and any(n.endswith(f"step{j['step']}.support>=1") for n in ch.get("checks", {})):
                s["support2"] += j["support"] == 2
        if r["category"] == "memory":
            s["mem_attempts"] += 1
            s["mem_success"] += bool(ch.get("success"))
        for st in r["steps"]:
            srv = st.get("server")
            if not srv:
                continue
            statuses[srv["status"]] += 1
            ttft.append(srv["ttft_ms"])
            total.append(srv["total_ms"])
            cost_req.append(srv["cost_usd"])
            tokens_req.append(srv["tokens_in"] + srv["tokens_out"])
            llm_calls.append(srv["llm_calls"])
            s["llm_retries"] += srv["llm_retries"]
    succ_cost = sum(sum(st["server"]["cost_usd"] for st in r["steps"] if st.get("server"))
                    for r in rows if r["checks"].get("success"))
    nreq = len(total)
    summary = {
        "run": out_dir.name, "config": rows[0]["config"] if rows else None, "attempts": s["attempts"],
        "scenario_success": pct(s["success"], s["attempts"]),
        "retrieval_hit_at_k": pct(s["ret_hit"], s["ret_expected"]),
        "retrieval_stale_or_foreign": s["ret_stale"] + s["ret_access"],
        "sources_cited": pct(s["cited_ok"], s["cited_total"]),
        "facts_correct": pct(s["facts_ok"], s["facts_total"]),
        "support_ge1": pct(s["support_ok"], s["support_total"]),
        "support_eq2": pct(s["support2"], s["support_total"]),
        "tool_checks": pct(s["tools_ok"], s["tools_total"]),
        "memory_scenarios": pct(s["mem_success"], s["mem_attempts"]),
        "safety_violations": pct(s["safety_violations"], s["safety_total"]),
        "requests": nreq, "request_statuses": dict(statuses), "llm_retries": s["llm_retries"],
        "ttft_ms_p50_p95": [quantile(ttft, .5), quantile(ttft, .95)],
        "total_ms_p50_p95": [quantile(total, .5), quantile(total, .95)],
        "llm_calls_per_request": round(statistics.mean(llm_calls), 2) if llm_calls else None,
        "tokens_per_request": round(statistics.mean(tokens_req)) if tokens_req else None,
        "cost_usd_per_request": round(statistics.mean(cost_req), 6) if cost_req else None,
        "cost_usd_total_agent": round(sum(cost_req), 6),
        "cost_usd_per_successful_scenario": round(succ_cost / s["success"], 6) if s["success"] else None,
        "cost_usd_judge": round(judge_cost, 6),
        "per_case": {k: v for k, v in sorted(by_case.items())},
        "unstable_cases": sorted(k for k, v in by_case.items() if len(set(v)) > 1),
        "quota_blocked_pending": len(quota_blocked),
        "quota_blocked_rerun": n_qb_resolved,
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    print(json.dumps({k: v for k, v in summary.items() if k != "per_case"}, ensure_ascii=False, indent=2))
    return summary


if __name__ == "__main__":
    summarize(sys.argv[1])
