import hashlib
import json
import os
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def load_config(name=None):
    name = name or os.environ.get("AGENT_CONFIG", "baseline")
    path = ROOT / "config" / f"{name}.yaml"
    cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    cfg["name"] = name
    prompt_text = (ROOT / cfg["prompt"]["file"]).read_text(encoding="utf-8")
    cfg["prompt"]["text"] = prompt_text
    # хэш конфигурации включает текст подсказки и схему инструментов
    from nimbus.tools import TOOL_SCHEMAS, TOOLS_VERSION
    blob = json.dumps({"cfg": {k: v for k, v in cfg.items() if k != "prompt"},
                       "prompt": prompt_text, "tools": TOOL_SCHEMAS}, sort_keys=True, ensure_ascii=False, default=str)
    cfg["hash"] = hashlib.sha256(blob.encode()).hexdigest()[:12]
    cfg["tools_version"] = TOOLS_VERSION
    cfg["code_version"] = git_commit()
    return cfg


def git_commit():
    if os.environ.get("GIT_COMMIT"):
        return os.environ["GIT_COMMIT"]
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True, timeout=3)
        dirty = subprocess.run(["git", "status", "--porcelain", "--", "nimbus", "config", "prompts", "sql"],
                               cwd=ROOT, capture_output=True, text=True, timeout=3).stdout.strip()
        return out.stdout.strip() + ("-dirty" if dirty else "")
    except Exception:
        return "unknown"


def database_url():
    return os.environ.get("DATABASE_URL", "postgresql://nimbus:nimbus@127.0.0.1:5433/nimbus")


def identities_from_env():
    # NIMBUS_TOKENS="alice:tok-a,anton:tok-b,..." ; роли и организации берутся из service_state
    raw = os.environ.get("NIMBUS_TOKENS", "")
    out = {}
    for pair in raw.split(","):
        if ":" in pair:
            user, token = pair.strip().split(":", 1)
            out[token] = user
    return out
