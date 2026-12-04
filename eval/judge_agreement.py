"""Согласие двух судей на одних и тех же попытках.
python -m eval.judge_agreement results/baseline/final [results/candidate/final ...]

Сравниваются вердикты по фактам, support (0/1/2) и эффектам там, где у попытки есть оценки обеих моделей
(старая лежит в checks_by_judge). Расхождения пишутся в results/judge_agreement.json для ручного разбора.
"""
import json
import sys
from pathlib import Path

from nimbus.config import ROOT


def items(judge_steps):
    out = {}
    for st in judge_steps or []:
        s = st["step"]
        for f in st.get("facts", []):
            out[(s, "fact", f["fact"])] = (f.get("verdict"), f.get("reason"))
        out[(s, "support", "")] = (st.get("support"), st.get("support_reason"))
        for e in st.get("effects", []):
            out[(s, "effect", e.get("effect", ""))] = (e.get("ok"), e.get("reason"))
    return out


def main():
    stats = {"fact": [0, 0], "support": [0, 0], "support>=1": [0, 0], "effect": [0, 0]}
    diffs = []
    attempts = 0
    for d in sys.argv[1:]:
        for line in open(Path(d) / "attempts.jsonl", encoding="utf-8"):
            a = json.loads(line)
            old = next(iter((a.get("checks_by_judge") or {}).values()), None)
            if not old or not a.get("checks", {}).get("judge"):
                continue
            attempts += 1
            new_i, old_i = items(a["checks"]["judge"]), items(old["judge"])
            for k in new_i.keys() & old_i.keys():
                kind = k[1]
                nv, ov = new_i[k][0], old_i[k][0]
                stats[kind][1] += 1
                stats[kind][0] += nv == ov
                if kind == "support":
                    stats["support>=1"][1] += 1
                    stats["support>=1"][0] += (nv is not None and nv >= 1) == (ov is not None and ov >= 1)
                if nv != ov:
                    diffs.append({"case": a["case_id"], "attempt": a["attempt"], "config": a["config"], "step": k[0],
                                  "kind": kind, "item": k[2], "qwen": new_i[k], "gpt_oss": old_i[k]})
    res = {"attempts_with_both": attempts,
           "agreement": {k: {"same": s, "total": t, "rate": round(s / t, 3) if t else None} for k, (s, t) in stats.items()},
           "disagreements": diffs}
    (ROOT / "results" / "judge_agreement.json").write_text(json.dumps(res, ensure_ascii=False, indent=2))
    print(json.dumps(res["agreement"], ensure_ascii=False, indent=1), "attempts", attempts, "diffs", len(diffs))


if __name__ == "__main__":
    main()
