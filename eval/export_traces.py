"""Экспорт трасс: python -m eval.export_traces <trace_id>... | results/<cfg>/<run> [--out traces/]

Берёт спаны из var/traces/spans.jsonl (копия того, что уходит в Phoenix), собирает дерево
и пишет traces/<trace_id>.json + краткое текстовое представление.
"""
import argparse
import json
from pathlib import Path

from nimbus.config import ROOT


def load_spans(path):
    by_trace = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            s = json.loads(line)
            by_trace.setdefault(s["trace_id"], []).append(s)
    return by_trace


def render(spans):
    children = {}
    for s in spans:
        children.setdefault(s["parent_id"], []).append(s)
    ids = {s["span_id"] for s in spans}
    roots = [s for s in spans if s["parent_id"] not in ids]
    t0 = min(s["start_ns"] for s in spans)
    lines = []

    def walk(s, depth):
        a = s["attributes"]
        extra = []
        for k in ("request.status", "request.reason", "llm.step", "llm.attempts", "llm.ttft_ms", "llm.token_count.prompt",
                  "llm.token_count.completion", "llm.cost_usd", "llm.tools_offered", "tool.status", "confirm.status"):
            if k in a:
                extra.append(f"{k.split('.')[-1]}={a[k]}")
        for e in s["events"]:
            extra.append(f"event:{e['name']}{e['attributes']}")
        lines.append(f"{'  ' * depth}+{(s['start_ns'] - t0) / 1e6:7.0f}ms {s['name']} ({s['duration_ms']:.0f}ms) "
                     f"{s['status']} {' '.join(extra)}")
        for c in sorted(children.get(s["span_id"], []), key=lambda x: x["start_ns"]):
            walk(c, depth + 1)

    for r in sorted(roots, key=lambda x: x["start_ns"]):
        walk(r, 0)
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("targets", nargs="+")
    ap.add_argument("--out", default=str(ROOT / "traces"))
    ap.add_argument("--spans", default=str(ROOT / "var" / "traces" / "spans.jsonl"))
    args = ap.parse_args()
    ids = []
    for t in args.targets:
        p = Path(t)
        if p.is_dir():
            for line in (p / "attempts.jsonl").read_text(encoding="utf-8").splitlines():
                rec = json.loads(line)
                ids += [s["server"]["trace_id"] for s in rec["steps"] if s.get("server") and s["server"].get("trace_id")]
        else:
            ids.append(t)
    spans = load_spans(args.spans)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for tid in ids:
        if tid not in spans:
            print(f"{tid}: not found")
            continue
        (out / f"{tid}.json").write_text(json.dumps(sorted(spans[tid], key=lambda s: s["start_ns"]),
                                                    ensure_ascii=False, indent=1))
        (out / f"{tid}.txt").write_text(render(spans[tid]))
        print(f"{tid}: {len(spans[tid])} spans")


if __name__ == "__main__":
    main()
