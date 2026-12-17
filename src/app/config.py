from __future__ import annotations

import json
import os
from pathlib import Path

CONFIG_NAME = os.getenv("CONFIG") or "candidate"
CONFIG_PATH = Path(os.getenv("CONFIG_PATH") or f"/app/configs/{CONFIG_NAME}.json")


def _load() -> dict:
    if CONFIG_PATH.exists():
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    return {}


CFG = _load()
VERSION = str(CFG.get("version") or CONFIG_NAME)
LLM = CFG.get("llm", {})
RAG = CFG.get("rag", {})
LIMITS = CFG.get("limits", {})
