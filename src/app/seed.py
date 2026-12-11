from __future__ import annotations

import json
from pathlib import Path

from rag import ensure_collection, index_documents

STATE_PATH = Path("/app/data/knowledge.jsonl")

def main() -> None:
    ensure_collection()
    docs = [json.loads(line) for line in STATE_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    n = index_documents(docs)
    print(f"indexed {n} documents")

if __name__ == "__main__":
    main()