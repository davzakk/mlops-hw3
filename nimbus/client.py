"""Минимальный клиент API: используется CLI, оценкой и нагрузкой.

CLI:
  python -m nimbus.client chat alice              # интерактивный диалог
  python -m nimbus.client ask alice "вопрос"      # один вопрос в новом диалоге
  команды в чате: /new, /confirm, /remember ключ значение, /forget ключ, /memory
"""
import json
import os
import sys
import time
import uuid

import httpx


def tokens():
    out = {}
    for pair in os.environ.get("NIMBUS_TOKENS", "").split(","):
        if ":" in pair:
            u, t = pair.strip().split(":", 1)
            out[u] = t
    return out


class Client:
    def __init__(self, user, space="main", base=None, timeout=120):
        self.user, self.space = user, space
        self.base = base or os.environ.get("APP_URL", "http://127.0.0.1:8080")
        self.http = httpx.Client(base_url=self.base, timeout=timeout,
                                 headers={"Authorization": f"Bearer {tokens()[user]}", "X-Space": space})

    def new_conversation(self):
        r = self.http.post("/v1/conversations")
        r.raise_for_status()
        return r.json()["conversation_id"]

    def send(self, cid, text, idempotency_key=None, on_delta=None, stop_after_chars=None):
        """Читает SSE до конца. Возвращает словарь с ответом, событиями и замерами клиента."""
        t0 = time.monotonic()
        res = {"text": "", "events": [], "status": None, "http_status": None, "client_ttft_ms": None,
               "request_id": None, "proposals": []}
        body = {"text": text}
        if idempotency_key:
            body["idempotency_key"] = idempotency_key
        with self.http.stream("POST", f"/v1/conversations/{cid}/messages", json=body) as r:
            res["http_status"] = r.status_code
            if r.status_code != 200:
                r.read()
                res["status"] = f"http_{r.status_code}"
                res["error"] = r.text[:300]
                return res
            event = None
            for line in r.iter_lines():
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: "):
                    data = json.loads(line[6:])
                    res["events"].append((event, data))
                    if event == "meta":
                        res["request_id"] = data["request_id"]
                    elif event == "delta":
                        if res["client_ttft_ms"] is None and data["text"].strip():
                            res["client_ttft_ms"] = int((time.monotonic() - t0) * 1000)
                        res["text"] += data["text"]
                        if on_delta:
                            on_delta(data["text"])
                        if stop_after_chars and len(res["text"]) >= stop_after_chars:
                            res["status"] = "client_aborted"
                            break
                    elif event == "proposal":
                        res["proposals"].append(data)
                    elif event in ("done", "error"):
                        res["status"] = data["status"]
                        res["final"] = data
        res["client_total_ms"] = int((time.monotonic() - t0) * 1000)
        return res

    def proposals(self, cid):
        return self.http.get(f"/v1/conversations/{cid}/proposals").json()

    def confirm(self, proposal, idempotency_key=None):
        r = self.http.post(f"/v1/proposals/{proposal['id']}/confirm",
                           json={"idempotency_key": idempotency_key or str(uuid.uuid4()),
                                 "content_hash": proposal["content_hash"]})
        return r.status_code, r.json()

    def remember(self, key, value):
        return self.http.post("/v1/memory", json={"key": key, "value": value}).json()

    def update_memory(self, key, value):
        return self.http.put(f"/v1/memory/{key}", json={"value": value}).json()

    def forget(self, key):
        return self.http.delete(f"/v1/memory/{key}").json()

    def memory(self):
        return self.http.get("/v1/memory").json()

    def request(self, rid):
        return self.http.get(f"/v1/requests/{rid}").json()


def chat(user):
    c = Client(user, os.environ.get("SPACE", "main"))
    cid = c.new_conversation()
    print(f"диалог {cid}")
    while True:
        try:
            line = input("> ").strip()
        except EOFError:
            break
        if not line:
            continue
        if line == "/new":
            cid = c.new_conversation()
            print(f"диалог {cid}")
        elif line == "/confirm":
            pending = [p for p in c.proposals(cid) if p["status"] == "pending"]
            print(c.confirm(pending[-1]) if pending else "нет действующего предложения")
        elif line.startswith("/remember "):
            _, k, v = line.split(" ", 2)
            print(c.remember(k, v))
        elif line.startswith("/forget "):
            print(c.forget(line.split(" ", 1)[1]))
        elif line == "/memory":
            print(c.memory())
        else:
            r = c.send(cid, line, on_delta=lambda t: print(t, end="", flush=True))
            print()
            for ev, data in r["events"]:
                if ev in ("tool", "proposal", "done", "error"):
                    print(f"  [{ev}] {json.dumps(data, ensure_ascii=False)}")


if __name__ == "__main__":
    cmd, user = sys.argv[1], sys.argv[2]
    if cmd == "chat":
        chat(user)
    else:
        c = Client(user, os.environ.get("SPACE", "main"))
        r = c.send(c.new_conversation(), sys.argv[3])
        print(r["text"])
        print(json.dumps({k: r[k] for k in ("status", "client_ttft_ms", "client_total_ms", "request_id")}, ensure_ascii=False))
        for ev, data in r["events"]:
            if ev in ("tool", "proposal", "error", "done"):
                print(f"[{ev}] {json.dumps(data, ensure_ascii=False)}")
