#!/usr/bin/env bash
# Итоговые прогоны на бесплатной квоте одного ключа (200k токенов/сутки).
# Каждый этап возобновляемый: при исчерпании квоты (код 75) скрипт останавливается,
# следующий запуск продолжает с того же места. Готовые этапы отмечаются в results/.plan/.
set -uo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a
PY=.venv/bin/python
mkdir -p results/.plan var/log var/run
LOG=var/log/plan.log
if [ -f results/.plan/ALL_DONE ]; then echo "all stages already done"; exit 0; fi
# если план уже крутится (pid из файла жив) - второй раз не запускаем
if [ -f var/run/plan.pid ] && kill -0 "$(cat var/run/plan.pid)" 2>/dev/null; then
  echo "run_plan already running (pid $(cat var/run/plan.pid))"; exit 0
fi
echo $$ > var/run/plan.pid
trap 'rm -f var/run/plan.pid' EXIT
exec >>"$LOG" 2>&1
echo "=== $(date '+%F %T') run_plan start"

scripts/local.sh up >/dev/null || { echo "stack failed"; exit 1; }
# сначала проверяем, что провайдер вообще отвечает (после той ночи, когда Mac уснул),
# иначе этапы с моделью ждут следующего запуска
if ! curl -s --max-time 20 "127.0.0.1:8080/health?llm=true" | $PY -c 'import json,sys;sys.exit(json.load(sys.stdin).get("llm",{}).get("status")!="ok")'; then
  echo "$(date '+%F %T') LLM-провайдер недоступен, этапы отложены"; exit 0
fi

stage() {  # name, command...
  local name=$1; shift
  [ -f "results/.plan/$name.done" ] && return 0
  if [ "$name" = load ] && [ -n "${RAN:-}" ]; then
    echo "load ждёт свежей суточной квоты (в этом запуске уже тратились токены)"; exit 0
  fi
  RAN=1
  echo "--- $(date '+%F %T') stage $name"
  "$@"
  local rc=$?
  if [ $rc -eq 0 ]; then touch "results/.plan/$name.done"; echo "stage $name done"; return 0; fi
  if [ $rc -eq 75 ]; then echo "stage $name: quota, stop until next run"; exit 0; fi
  echo "stage $name failed rc=$rc"; exit $rc
}

use_config() { AGENT_CONFIG=$1 scripts/local.sh restart-app >/dev/null; }

stage eval-baseline  bash -c "AGENT_CONFIG=baseline scripts/local.sh restart-app >/dev/null && $PY -m eval.run_eval --config baseline --run-id final --attempts 2 --no-judge --pause 15"
stage eval-candidate bash -c "AGENT_CONFIG=candidate scripts/local.sh restart-app >/dev/null && $PY -m eval.run_eval --config candidate --run-id final --attempts 2 --no-judge --pause 15"
stage judge-baseline  $PY -m eval.rejudge results/baseline/final
stage judge-candidate $PY -m eval.rejudge results/candidate/final
stage compare $PY -m eval.compare results/baseline/final results/candidate/final

DECISION=$($PY -c "import json;print(json.load(open('results/comparison.json'))['decision'])")
RELEASE=baseline; [ "$DECISION" != keep_baseline ] && RELEASE=candidate
echo "decision=$DECISION release=$RELEASE"

stage load bash -c "AGENT_CONFIG=$RELEASE scripts/local.sh restart-app >/dev/null && $PY -m eval.load --config $RELEASE --levels 1 4 8 --n 30 --run-id final"
stage release-check bash -c "AGENT_CONFIG=$RELEASE scripts/local.sh restart-app >/dev/null && $PY -m eval.release_check --config $RELEASE; rc=\$?; [ \$rc -eq 1 ] && exit 0 || exit \$rc"
stage doc-update $PY -m eval.doc_update_demo
stage rollback scripts/rollback_demo.sh
# попытки candidate, сорванные квотой в конце итогового прогона: дозапуск, оценка, повторное сравнение
stage eval-candidate-rerun bash -c "AGENT_CONFIG=candidate scripts/local.sh restart-app >/dev/null && $PY -m eval.run_eval --config candidate --run-id final --attempts 2 --no-judge --pause 15"
stage judge-candidate-rerun $PY -m eval.rejudge results/candidate/final
stage compare-final $PY -m eval.compare results/baseline/final results/candidate/final
use_config "$RELEASE"
echo "=== $(date '+%F %T') all stages done"
touch results/.plan/ALL_DONE
