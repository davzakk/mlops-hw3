#!/usr/bin/env bash
# Локальный режим без Docker: Postgres (бинарники pgserver) + domain + app + Phoenix как фоновые процессы.
# Данные в var/, pid-файлы в var/run/. Использование: scripts/local.sh up|down|restart-app|status|clean
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT=$(pwd)
VENV=${VENV:-.venv}
PY="$VENV/bin/python"
mkdir -p var/run var/log
_CFG=${AGENT_CONFIG:-}
set -a; [ -f .env ] && . ./.env; set +a
# конфигурация из вызова (make switch CONFIG=...) важнее значения по умолчанию в .env
[ -n "$_CFG" ] && export AGENT_CONFIG=$_CFG
PGBIN=$("$PY" -c "import pgserver,os;print(os.path.dirname(pgserver.__file__))")/pginstall/bin
PGPORT=${PGPORT:-5433}

pg_up() {
  if [ ! -f var/pg/PG_VERSION ]; then
    "$PGBIN/initdb" -D var/pg -U nimbus --auth=trust -E UTF8 --locale=C >/dev/null
  fi
  if ! "$PGBIN/pg_ctl" -D var/pg status >/dev/null 2>&1; then
    "$PGBIN/pg_ctl" -D var/pg -l var/log/postgres.log -o "-p $PGPORT -h 127.0.0.1 -k ''" -w start >/dev/null
  fi
  "$PGBIN/psql" -h 127.0.0.1 -p "$PGPORT" -U nimbus -d postgres -tAc "select 1 from pg_database where datname='nimbus'" | grep -q 1 \
    || "$PGBIN/psql" -h 127.0.0.1 -p "$PGPORT" -U nimbus -d postgres -qc "create database nimbus"
}

start() {  # name, command...
  local name=$1; shift
  if [ -f "var/run/$name.pid" ] && kill -0 "$(cat var/run/$name.pid)" 2>/dev/null; then return; fi
  nohup "$@" >>"var/log/$name.log" 2>&1 &
  echo $! >"var/run/$name.pid"
}

stop() {
  local name=$1
  if [ -f "var/run/$name.pid" ]; then
    kill "$(cat var/run/$name.pid)" 2>/dev/null || true
    for _ in $(seq 1 50); do kill -0 "$(cat var/run/$name.pid)" 2>/dev/null || break; sleep 0.2; done
    rm -f "var/run/$name.pid"
  fi
}

wait_http() {
  for _ in $(seq 1 120); do curl -sf "$1" >/dev/null 2>&1 && return 0; sleep 0.5; done
  echo "timeout waiting for $1" >&2; return 1
}

app_up() {
  start app "$VENV/bin/uvicorn" nimbus.main:app --host 127.0.0.1 --port 8080 --timeout-graceful-shutdown 5
  wait_http http://127.0.0.1:8080/health
}

case "${1:-up}" in
  up)
    pg_up
    if [ -x .venv-phoenix/bin/phoenix ]; then
      PHOENIX_WORKING_DIR="$ROOT/var/phoenix" start phoenix .venv-phoenix/bin/phoenix serve
      wait_http http://127.0.0.1:6006/ || true
    fi
    start domain "$VENV/bin/uvicorn" nimbus.domain_service:app --host 127.0.0.1 --port 8081
    wait_http http://127.0.0.1:8081/health
    app_up
    echo "up: app http://127.0.0.1:8080  domain :8081  postgres :$PGPORT  phoenix http://127.0.0.1:6006"
    ;;
  restart-app)
    stop app; app_up; echo "app restarted (config ${AGENT_CONFIG:-baseline})"
    ;;
  down)
    stop app; stop domain; stop phoenix
    "$PGBIN/pg_ctl" -D var/pg -m fast stop >/dev/null 2>&1 || true
    echo "down (data kept in var/)"
    ;;
  status)
    for n in app domain phoenix; do
      if [ -f var/run/$n.pid ] && kill -0 "$(cat var/run/$n.pid)" 2>/dev/null; then echo "$n: running"; else echo "$n: stopped"; fi
    done
    "$PGBIN/pg_ctl" -D var/pg status >/dev/null 2>&1 && echo "postgres: running" || echo "postgres: stopped"
    ;;
  clean)
    "$0" down
    rm -rf var/pg var/phoenix var/log var/run var/traces
    echo "removed project data in var/ (models cache var/models kept)"
    ;;
esac
