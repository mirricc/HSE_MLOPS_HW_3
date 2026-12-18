#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
echo "=== $(date -u +%FT%TZ) load baseline 1/4/8 (30/level, warmup 2) ==="
for c in 1 4 8; do
  make load CONFIG=baseline CONCURRENCY=$c OUT_NAME=load_baseline_c${c}.json
done
echo "=== $(date -u +%FT%TZ) load done ==="
