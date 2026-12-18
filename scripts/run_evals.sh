#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

echo "=== $(date -u +%FT%TZ) evals after fixes ==="
make eval CONFIG=candidate CASES_PATH=data/cases_eval.jsonl OUT_NAME=eval_eval_candidate_run1.json TRACES_NAME=eval_eval_traces_candidate.json
make eval CONFIG=candidate CASES_PATH=data/cases_eval.jsonl OUT_NAME=eval_eval_candidate_run2.json TRACES_NAME=eval_eval_traces_candidate.json
make eval CONFIG=baseline CASES_PATH=data/cases_eval.jsonl OUT_NAME=eval_eval_baseline_run1.json TRACES_NAME=eval_eval_traces_baseline.json
make eval CONFIG=baseline CASES_PATH=data/cases_eval.jsonl OUT_NAME=eval_eval_baseline_run2.json TRACES_NAME=eval_eval_traces_baseline.json
make eval-custom
make eval CONFIG=candidate CASES_PATH=data/cases_dev.jsonl OUT_NAME=eval_dev_candidate_run1.json TRACES_NAME=eval_traces_candidate.json
echo "=== $(date -u +%FT%TZ) all evals done ==="
