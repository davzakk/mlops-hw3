#!/bin/bash
# двойной клик - и план крутится в отдельном окне Terminal.app
cd "$(dirname "$0")/.."
caffeinate -i scripts/plan_loop.sh
