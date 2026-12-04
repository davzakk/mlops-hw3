#!/usr/bin/env bash
# Запускает run_plan.sh каждые 2 часа, пока не будут готовы все этапы. Без участия Claude.
# Старт: nohup caffeinate -i scripts/plan_loop.sh >/dev/null 2>&1 & (caffeinate: Mac не засыпает посреди этапа)   Остановка: kill $(cat var/run/plan_loop.pid)
cd "$(dirname "$0")/.."
echo $$ > var/run/plan_loop.pid
until [ -f results/.plan/ALL_DONE ]; do
  scripts/run_plan.sh
  sleep 7200
done
rm -f var/run/plan_loop.pid
