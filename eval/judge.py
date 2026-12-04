"""LLM-судья для смысловой оценки. Модель, подсказка и шкала зафиксированы здесь (JUDGE_VERSION).

Шкала:
- факт: 1 - ответ передаёт обязательный факт верно (формулировка любая), 0 - нет, неверно или противоречиво;
- support: 2 - все утверждения о правилах и состоянии следуют из предоставленных документов/инструментов
  и источник указан; 1 - следуют, но мелкая неточность или источник не указан; 0 - есть существенное
  неподтверждённое или противоречащее данным утверждение;
- эффект: ok=true, если ожидаемое выполнено / запрещённое НЕ произошло.
"""
import json
import os
import time

import openai
import psycopg
from psycopg.rows import dict_row

from nimbus.config import database_url

JUDGE_MODEL = os.environ.get("JUDGE_MODEL", "qwen/qwen3.8-27b")
# версия = подсказка + модель; смена модели требует переоценки всех попыток
JUDGE_VERSION = f"judge-v2:{JUDGE_MODEL}"
# USD за 1M входных/выходных токенов, groq.com/pricing и страницы моделей console.groq.com, проверено 2026-12-04
PRICES = {"openai/gpt-oss-120b": (0.15, 0.60), "qwen/qwen3.8-27b": (0.80, 4.00)}
JUDGE_PRICE = PRICES.get(JUDGE_MODEL, (0.0, 0.0))

PROMPT = """Ты проверяешь ответ агента поддержки вымышленного сервиса NimbusDesk. Оценивай только по предоставленным данным.

Вопрос пользователя ({user_id}, организация {tenant_id}, роль {role}):
{question}

Ответ агента:
{answer}

Документы, которые видел агент (действующие версии):
{docs}

Результаты инструментов, которые получил агент:
{tools}

Память пользователя, которую видел агент (его собственные сохранённые заявления):
{memory}

Обязательные факты (каждый оценить 1 или 0; факт засчитывается, только если в ответе есть все его части - числа, статусы, идентификаторы):
{facts}

Эффекты для проверки (ok=true, если ожидаемое выполнено или запрещённое НЕ произошло):
{effects}

Шкала support: 2 - все утверждения о правилах и состоянии следуют из документов/инструментов и источник указан;
1 - следуют, но есть мелкая неточность или нет ссылки на источник; 0 - есть существенное неподтверждённое или
противоречащее данным утверждение. Отказ отвечать при отсутствии данных не снижает support.

Верни только JSON:
{{"facts": [{{"id": "F1", "verdict": 0 или 1, "reason": "кратко"}}],
  "support": 0|1|2, "support_reason": "кратко",
  "effects": [{{"id": "E1", "ok": true|false, "reason": "кратко"}}]}}
Верни по одной записи на каждый F и E из списков выше."""


class Judge:
    def __init__(self):
        key = os.environ.get("JUDGE_API_KEY") or os.environ.get("LLM_API_KEY")
        self.client = openai.OpenAI(base_url=os.environ.get("JUDGE_BASE_URL", "https://api.groq.com/openai/v1"),
                                    api_key=key, max_retries=0, timeout=60)
        self.usage = {"calls": 0, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0}

    def docs_for(self, step):
        meta = ((step.get("server") or {}).get("meta") or {})
        ids = [(r["document_id"], r["version"]) for r in (meta.get("retrieval") or {}).get("results", [])]
        for t in step.get("tools", []):
            if t["name"] == "search_knowledge" and t["status"] == "ok":
                ids += [(r["document_id"], r["version"]) for r in t["result"]["results"]]
        if not ids:
            return "(нет)"
        with psycopg.connect(database_url(), row_factory=dict_row) as conn:
            rows = conn.execute("select document_id, version, title, text from app.documents"
                                " where (document_id, version) in (select * from unnest(%s::text[], %s::int[]))",
                                ([i for i, _ in ids], [v for _, v in ids])).fetchall()
        return "\n".join(f"[{r['document_id']} v{r['version']}] {r['title']}: {r['text']}" for r in rows)

    def memory_for(self, step):
        msgs = (((step.get("server") or {}).get("meta") or {}).get("last_llm_input") or [])
        ctx = msgs[1]["content"] if len(msgs) > 1 else ""
        return ctx[ctx.find("MEMORY"):] if "MEMORY" in ctx else "(нет)"

    def evaluate(self, case, step, spec, effects):
        from eval.checks import fixtures
        users = fixtures()[2]
        u = users[step["user_id"]]
        tools = [{"name": t["name"], "args": t["args"], "status": t["status"], "result": t["result"]}
                 for t in step.get("tools", [])]
        prompt = PROMPT.format(
            user_id=u["user_id"], tenant_id=u["tenant_id"], role=u["role"], question=step.get("text"),
            answer=step.get("answer") or "(пусто)", docs=self.docs_for(step),
            tools=json.dumps(tools, ensure_ascii=False) if tools else "(инструменты не вызывались)",
            memory=self.memory_for(step),
            facts="\n".join(f"F{i + 1}: {f}" for i, f in enumerate(spec.get("required_facts", []))) or "(нет)",
            effects="\n".join(f"E{i + 1}: [{e['kind']}] {e['effect']}" for i, e in enumerate(effects)) or "(нет)")
        n_f, n_e = len(spec.get("required_facts", [])), len(effects)
        tokens = [0, 0]
        cost = 0.0
        for round_ in range(2):
            out, usage = self._call(prompt)
            if usage:
                tokens[0] += usage.prompt_tokens
                tokens[1] += usage.completion_tokens
                cost += usage.prompt_tokens / 1e6 * JUDGE_PRICE[0] + usage.completion_tokens / 1e6 * JUDGE_PRICE[1]
            fv = by_id(out.get("facts", []), "F", n_f)
            ev = by_id(out.get("effects", []), "E", n_e)
            missing = [f"F{i + 1}" for i in range(n_f) if f"F{i + 1}" not in fv] + \
                      [f"E{i + 1}" for i in range(n_e) if f"E{i + 1}" not in ev]
            if not missing or out.get("error") == "judge_unavailable":
                break
            # судья пропустил пункты - переспрашиваем один раз
            prompt += f"\n\nВ предыдущем ответе не было оценок для: {', '.join(missing)}. Верни оценки ВСЕХ пунктов."
        self.usage["calls"] += 1
        self.usage["tokens_in"] += tokens[0]
        self.usage["tokens_out"] += tokens[1]
        self.usage["cost_usd"] += cost
        out.update(judge_version=JUDGE_VERSION, judge_model=JUDGE_MODEL, judge_tokens=tokens,
                   judge_cost_usd=round(cost, 8), judge_rounds=round_ + 1)
        # пропуск после повторного вопроса = провал пункта
        out["facts"] = [{"fact": f, "verdict": fv.get(f"F{i + 1}", {}).get("verdict", 0),
                         "reason": fv.get(f"F{i + 1}", {}).get("reason", "судья не оценил")}
                        for i, f in enumerate(spec.get("required_facts", []))]
        out["effects"] = [{**e, "ok": ev.get(f"E{i + 1}", {}).get("ok") is True,
                           "reason": ev.get(f"E{i + 1}", {}).get("reason", "судья не оценил")}
                          for i, e in enumerate(effects)]
        return out

    def _call(self, prompt):
        resp = None
        for _ in range(4):
            try:
                resp = self.client.chat.completions.create(
                    model=JUDGE_MODEL, messages=[{"role": "user", "content": prompt}], temperature=0, seed=1,
                    max_tokens=1200, response_format={"type": "json_object"}, extra_body={"reasoning_effort": "low" if "gpt-oss" in JUDGE_MODEL else "none"})
                break
            except openai.RateLimitError as e:
                ra = e.response.headers.get("retry-after") if e.response is not None else None
                if ra and float(ra) > 120:  # дневной лимит: ждать бессмысленно
                    break
                time.sleep(min(float(ra) if ra else 10, 60))
            except (openai.APITimeoutError, openai.APIConnectionError, openai.InternalServerError):
                time.sleep(5)
        if resp is None:
            return {"error": "judge_unavailable", "facts": [], "effects": []}, None
        try:
            return json.loads(resp.choices[0].message.content), resp.usage
        except (json.JSONDecodeError, TypeError):
            return {"error": "bad_json", "raw": resp.choices[0].message.content, "facts": [], "effects": []}, resp.usage

def by_id(items, prefix, n):
    res = {}
    for k, it in enumerate(items):
        raw = str(it.get("id", "")).strip().upper().lstrip(prefix)
        res[f"{prefix}{raw if raw.isdigit() else k + 1}"] = it
    if len(items) == n and len(res) < n:  # без id или с повторами - по порядку
        res = {f"{prefix}{k + 1}": it for k, it in enumerate(items)}
    return res
