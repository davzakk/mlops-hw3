import json
import os
import sys

import httpx

url = os.environ.get("APP_URL", "http://127.0.0.1:8080")
try:
    r = httpx.get(f"{url}/health", params={"llm": "true"}, timeout=15)
    h = r.json()
except Exception as e:
    print(f"app: недоступно ({type(e).__name__})")
    sys.exit(1)
llm = h.pop("llm", None)
print("приложение и зависимости:", json.dumps(h, ensure_ascii=False))
print("LLM (отдельно):", json.dumps(llm, ensure_ascii=False))
sys.exit(0 if r.status_code == 200 else 1)
