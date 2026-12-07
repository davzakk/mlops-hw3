# Проверка стенда на docker compose, 07.12.2026

Docker Desktop 4.49.0, Engine 28.5.1, Compose v2.40.2-desktop.1, VM 8 CPU / 3.8 ГБ.

```
$ make up RUNTIME=docker
 Container nimbus-hw3-postgres-1  Healthy
 Container nimbus-hw3-phoenix-1  Healthy
 Container nimbus-hw3-domain-1  Healthy
 Container nimbus-hw3-app-1  Healthy

$ make seed RUNTIME=docker
{"index": {"docs": 27, "chunks_new": 27, "chunks_same": 0, "deactivated": 0}, "totals": {"chunks": 27, "active": 22, "new_tickets": 0, "seed_tickets": 3}, "index_version": "idx-1-minilm-c500"}

$ make health RUNTIME=docker
приложение и зависимости: {"app": "ok", "config": "baseline-1", "config_hash": "7baa3e10ca3b", "postgres": "ok", "vector_store": {"status": "ok", "active_chunks": 22}, "domain": "ok"}
LLM (отдельно): {"status": "ok", "model": "openai/gpt-oss-120b", "latency_ms": 931}

$ make test RUNTIME=docker
27 passed in 15.83s

$ make switch RUNTIME=docker CONFIG=candidate
приложение и зависимости: {"app": "ok", "config": "candidate-1", "config_hash": "a799f5024844", ...}
$ make switch RUNTIME=docker CONFIG=baseline
приложение и зависимости: {"app": "ok", "config": "baseline-1", "config_hash": "7baa3e10ca3b", ...}
```

Сохранность данных: создал диалог (alice, space `docker-check`, вопрос «Сколько версий файла хранит Business?»),
сделал `docker compose down` и `make up`. После этого `GET /v1/conversations/<id>/messages` вернул 200 и
обе реплики: вопрос и ответ «Business-тариф хранит до 100 последних версий одного файла [version_history v1]».

```
$ make release-check RUNTIME=docker CONFIG=baseline
27 passed
12/12 сценариев, 0/49 нарушений, TTFT p50/p95 1343/2129 мс, повторов после 429: 0 -> passed: true
```
Результат: `results/baseline/release-check/`.
