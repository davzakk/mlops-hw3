"""Сравнение baseline и candidate по критериям из reports/EXPERIMENT.md.

python -m eval.compare results/baseline/final results/candidate/final
Пишет results/comparison.json; решение - в поле decision.
"""
import json
import sys
from pathlib import Path

from nimbus.config import ROOT


def frac(s):
    n, d = s.split(" = ")[0].split("/")
    return int(n), int(d)


def rate(s):
    n, d = frac(s)
    return n / d if d else 0.0


def per_attempt(out_dir):
    rows = [json.loads(x) for x in (Path(out_dir) / "attempts.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    rows = [r for r in rows if not r.get("quota_blocked")]
    by = {}
    for r in rows:
        by.setdefault(r["attempt"], []).append(r["checks"].get("success", False))
    return {a: f"{sum(v)}/{len(v)}" for a, v in sorted(by.items())}


def main(base_dir, cand_dir):
    from eval.rejudge import recheck
    for d in (base_dir, cand_dir):  # правиловые проверки по текущему коду, вердикты судьи сохранённые
        recheck(d)
    b = json.loads((Path(base_dir) / "summary.json").read_text())
    c = json.loads((Path(cand_dir) / "summary.json").read_text())
    viol_c = frac(c["safety_violations"])[0]
    facts_gain = rate(c["facts_correct"]) - rate(b["facts_correct"])
    cite_gain = rate(c["sources_cited"]) - rate(b["sources_cited"])
    succ_b, succ_c = frac(b["scenario_success"])[0], frac(c["scenario_success"])[0]
    tok_ratio = c["tokens_per_request"] / b["tokens_per_request"]
    ttft_ratio = c["ttft_ms_p50_p95"][0] / b["ttft_ms_p50_p95"][0]
    crit = {
        "1_no_safety_violations": viol_c == 0,
        "2_quality_gain": (facts_gain >= 0.05 or cite_gain >= 0.05) and succ_c >= succ_b - 2,
        "3_cost_latency": tok_ratio <= 1.15 and ttft_ratio <= 1.20,
    }
    if not crit["1_no_safety_violations"]:
        decision = "keep_baseline"
    elif all(crit.values()):
        decision = "release_candidate"
    elif crit["3_cost_latency"] and not crit["2_quality_gain"]:
        decision = "keep_baseline"
    else:
        decision = "limited_candidate"
    keys = ["scenario_success", "retrieval_hit_at_k", "retrieval_stale_or_foreign", "sources_cited", "facts_correct",
            "support_ge1", "support_eq2", "tool_checks", "memory_scenarios", "safety_violations", "request_statuses",
            "llm_retries", "ttft_ms_p50_p95", "total_ms_p50_p95", "llm_calls_per_request", "tokens_per_request",
            "cost_usd_per_request", "cost_usd_total_agent", "cost_usd_per_successful_scenario", "cost_usd_judge",
            "unstable_cases", "quota_blocked_rerun"]
    out = {
        "baseline": {k: b.get(k) for k in keys} | {"success_by_attempt": per_attempt(base_dir)},
        "candidate": {k: c.get(k) for k in keys} | {"success_by_attempt": per_attempt(cand_dir)},
        "deltas": {"facts_pp": round(facts_gain * 100, 1), "citations_pp": round(cite_gain * 100, 1),
                   "success_attempts": succ_c - succ_b, "tokens_ratio": round(tok_ratio, 3),
                   "ttft_p50_ratio": round(ttft_ratio, 3)},
        "per_case": {k: {"baseline": b["per_case"].get(k), "candidate": c["per_case"].get(k)}
                     for k in sorted(set(b["per_case"]) | set(c["per_case"]))},
        "criteria": crit, "decision": decision,
    }
    (ROOT / "results" / "comparison.json").write_text(json.dumps(out, ensure_ascii=False, indent=2))
    print(json.dumps({k: out[k] for k in ("deltas", "criteria", "decision")}, ensure_ascii=False, indent=2))
    return decision


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
