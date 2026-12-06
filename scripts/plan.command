#!/bin/bash
# запуск плана в Terminal.app, чтобы не зависеть от сессии Claude
cd "$(dirname "$0")/.."
caffeinate -i scripts/plan_loop.sh
