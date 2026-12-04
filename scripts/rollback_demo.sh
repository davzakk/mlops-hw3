#!/usr/bin/env bash
# Переключение baseline -> candidate -> baseline без потери диалогов (локальный режим).
# Результат: results/rollback_demo.txt
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a
PY=.venv/bin/python
OUT=results/rollback_demo.txt
: > "$OUT"
log() { echo "$*" | tee -a "$OUT"; }

AGENT_CONFIG=baseline scripts/local.sh restart-app >/dev/null
log "1. приложение: $(curl -s 127.0.0.1:8080/health | $PY -c 'import json,sys;h=json.load(sys.stdin);print(h["config"],h["config_hash"])')"
CID=$($PY - <<'EOF'
from nimbus.client import Client
c = Client("alice", "rollback-demo")
cid = c.new_conversation()
r = c.send(cid, "Сколько дней хранится корзина на Team?")
if r["status"] != "completed":
    raise SystemExit(75)  # модель недоступна: демонстрация не засчитывается
print(cid)
EOF
)
log "   диалог $CID, первая реплика на baseline"

AGENT_CONFIG=candidate scripts/local.sh restart-app >/dev/null
log "2. переключено: $(curl -s 127.0.0.1:8080/health | $PY -c 'import json,sys;h=json.load(sys.stdin);print(h["config"],h["config_hash"])')"
CID=$CID $PY - <<'EOF' | tee -a "$OUT"
import os
from nimbus.client import Client
c = Client("alice", "rollback-demo")
r = c.send(os.environ["CID"], "А на Business?")
print("   вторая реплика в том же диалоге:", r["status"])
if r["status"] != "completed":
    raise SystemExit(75)
EOF

AGENT_CONFIG=baseline scripts/local.sh restart-app >/dev/null
log "3. откат: $(curl -s 127.0.0.1:8080/health | $PY -c 'import json,sys;h=json.load(sys.stdin);print(h["config"],h["config_hash"])')"
CID=$CID $PY - <<'EOF' | tee -a "$OUT"
import os
import psycopg
from nimbus.client import Client
from nimbus.config import database_url
c = Client("alice", "rollback-demo")
msgs = c.http.get(f"/v1/conversations/{os.environ['CID']}/messages").json()
print(f"   после отката в диалоге {len(msgs)} сообщений (ожидается 4)")
with psycopg.connect(database_url()) as conn:
    for row in conn.execute("select started_at::time(0), config_version, config_hash, status from app.requests"
                            " where conversation_id=%s order by started_at", (os.environ["CID"],)):
        print("   запрос:", *row)
EOF
