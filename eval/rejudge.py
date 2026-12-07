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


class StoredJudge:
    """Возвращает уже сохранённые вердикты судьи: пересчёт правил без новых вызовов модели."""

    def __init__(self, judged):
        self.by_step = {j["step"]: j for j in judged}

    def evaluate(self, case, step, spec, effects):
        v = {k: x for k, x in self.by_step[step["i"]].items() if k != "step"}
        return v


def load_cases(out_dir):
    manifest = json.loads((Path(out_dir) / "manifest.json").read_text())
    cases = {}
    for p in manifest["cases"]:
        for line in (ROOT / p).read_text(encoding="utf-8").splitlines():
            if line.strip():
                c = json.loads(line)
                cases[c["case_id"]] = c
    return cases


def recheck(out_dir):
    """Пересчитывает проверки-правила по уже оценённым попыткам (нужно было после фикса регулярки ссылок).
    Судью заново не зовём, берём сохранённые вердикты."""
    out_dir = Path(out_dir)
    cases = load_cases(out_dir)
    path = out_dir / "attempts.jsonl"
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    changed = 0
    for r in rows:
        if not r.get("judged"):
            continue
        new = check_attempt(cases[r["case_id"]], r, StoredJudge(r["checks"]["judge"]))
        if new["failed"] != r["checks"]["failed"]:
            changed += 1
            print("recheck", r["case_id"], r["attempt"], r["checks"]["failed"], "->", new["failed"], flush=True)
        r["checks"] = new
    path.write_text("".join(json.dumps(x, ensure_ascii=False, default=str) + "\n" for x in rows))
    summarize(out_dir)
    return changed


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
    if sys.argv[1] == "--recheck":
        for d in sys.argv[2:]:
            recheck(d)
    else:
        main(sys.argv[1])
