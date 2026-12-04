"""Смысловая оценка уже выполненного прогона: python -m eval.rejudge results/<cfg>/<run>

Прогон агента (--no-judge) и судья разделены, чтобы делить дневную квоту одного ключа.
Попытки с judged=true пропускаются; при недоступности судьи (квота) выход с кодом 75, повтор продолжит.
"""
import json
import sys
from pathlib import Path

from eval.checks import check_attempt
from eval.judge import JUDGE_VERSION, Judge
from eval.summarize import summarize
from nimbus.config import ROOT


def main(out_dir):
    out_dir = Path(out_dir)
    manifest = json.loads((out_dir / "manifest.json").read_text())
    cases = {}
    for p in manifest["cases"]:
        for line in (ROOT / p).read_text(encoding="utf-8").splitlines():
            if line.strip():
                c = json.loads(line)
                cases[c["case_id"]] = c
    path = out_dir / "attempts.jsonl"
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    judge = Judge()
    stopped = False
    for r in rows:
        if r.get("quota_blocked") or r.get("harness_error"):
            continue
        if r.get("judged") and r.get("judge_version") == JUDGE_VERSION:
            continue
        if r.get("judged"):
            # оценка другой версией судьи сохраняется для сравнения судей
            r.setdefault("checks_by_judge", {})[r.get("judge_version") or "judge-v2:openai/gpt-oss-120b"] = r["checks"]
        checks = check_attempt(cases[r["case_id"]], r, judge)
        if any(j.get("error") == "judge_unavailable" for j in checks.get("judge", [])):
            stopped = True
            break
        r["checks"], r["judged"], r["judge_version"] = checks, True, JUDGE_VERSION
        print(r["case_id"], r["attempt"], checks["success"], checks["failed"], flush=True)
        path.write_text("".join(json.dumps(x, ensure_ascii=False, default=str) + "\n" for x in rows))
    summarize(out_dir)
    if stopped:
        print("судья недоступен (квота), повторный запуск продолжит")
        sys.exit(75)


if __name__ == "__main__":
    main(sys.argv[1])
