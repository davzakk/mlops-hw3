#!/usr/bin/env bash
# Запускает run_plan.sh, пока не будут готовы все этапы. Без участия Claude.
# START_AT (необязательно, "YYYY-mm-dd HH:MM"): первый запуск не раньше этого времени - чтобы скользящее
# суточное окно квоты успело освободиться. После остановки по квоте следующий запуск через 6 ч, иначе через 2 ч.
# Старт: START_AT="..." nohup caffeinate -i scripts/plan_loop.sh >/dev/null 2>&1 &   Остановка: kill $(cat var/run/plan_loop.pid)
cd "$(dirname "$0")/.."
echo $$ > var/run/plan_loop.pid
if [ -n "${START_AT:-}" ]; then
  target=$(date -j -f "%Y-%m-%d %H:%M" "$START_AT" +%s)
  while [ "$(date +%s)" -lt "$target" ]; do sleep 300; done
fi
until [ -f results/.plan/ALL_DONE ]; do
  scripts/run_plan.sh
  if tail -1 var/log/plan.log | grep -q "quota"; then sleep 21600; else sleep 7200; fi
done
rm -f var/run/plan_loop.pid
