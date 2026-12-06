#!/bin/bash
# добор нагрузочных уровней до 30 запросов, запускается в Terminal.app
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a
scripts/local.sh up >/dev/null
AGENT_CONFIG=baseline scripts/local.sh restart-app >/dev/null
caffeinate -i .venv/bin/python -m eval.load --config baseline --levels 1 4 8 --n 30 --run-id final 2>&1 | tee var/log/load_topup.log
echo "exit ${PIPESTATUS[0]}" >> var/log/load_topup.log
