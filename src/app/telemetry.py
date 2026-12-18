from __future__ import annotations

import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

TRACES_PATH = Path(os.getenv("TRACES_PATH", "/app/artifacts/traces.jsonl"))
TRACES_PATH.parent.mkdir(parents=True, exist_ok=True)

_lock = threading.Lock()
_current_trace_id: str | None = None
_current_span_id: str | None = None

# Простой счётчик для метрик (in-process, сбрасывается при рестарте)
_metrics: dict[str, float] = {
    "agent_ttft_seconds_sum": 0.0,
    "agent_ttft_count": 0,
    "agent_llm_ttft_seconds_sum": 0.0,
    "agent_llm_ttft_count": 0,
    "agent_requests_total": 0,
    "agent_requests_ok": 0,
    "agent_requests_error": 0,
    "agent_requests_cancelled": 0,
    "agent_requests_timeout": 0,
    "agent_llm_calls_total": 0,
    "agent_llm_retries_total": 0,
    "agent_llm_duration_seconds_sum": 0.0,
    "agent_llm_tokens_input": 0,
    "agent_llm_tokens_output": 0,
    "agent_tool_calls_total": 0,
    "agent_tool_calls_ok": 0,
    "agent_tool_calls_error": 0,
    "agent_budget_exceeded_total": 0,
    "agent_rag_searches_total": 0,
    "agent_cost_usd_total": 0.0,
}

# Условная цена за 1K токенов (для локальной модели — заглушка для отчёта)
COST_PER_1K_INPUT = float(os.getenv("COST_PER_1K_INPUT", "0.0001"))
COST_PER_1K_OUTPUT = float(os.getenv("COST_PER_1K_OUTPUT", "0.0002"))


@dataclass
class Span:
    name: str
    trace_id: str
    span_id: str
    parent_span_id: str | None
    start_ns: int
    end_ns: int = 0
    attributes: dict[str, Any] = field(default_factory=dict)
    status: str = "OK"
    error: str | None = None

    def duration_ms(self) -> float:
        return (self.end_ns - self.start_ns) / 1_000_000

    def to_dict(self) -> dict:
        return {
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "name": self.name,
            "start_ns": self.start_ns,
            "end_ns": self.end_ns,
            "duration_ms": round(self.duration_ms(), 3),
            "status": self.status,
            "error": self.error,
            "attributes": self.attributes,
        }


def new_trace_id() -> str:
    return uuid.uuid4().hex


def _write_span(span: Span) -> None:
    with _lock:
        with TRACES_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(span.to_dict(), ensure_ascii=False) + "\n")

def record_ttft(seconds: float) -> None:
    record_metric("agent_ttft_seconds_sum", seconds)
    record_metric("agent_ttft_count", 1)


def record_llm_ttft(seconds: float) -> None:
    record_metric("agent_llm_ttft_seconds_sum", seconds)
    record_metric("agent_llm_ttft_count", 1)

@contextmanager
def span(
    name: str,
    trace_id: str | None = None,
    parent_span_id: str | None = None,
    attributes: dict[str, Any] | None = None,
) -> Iterator[Span]:
    global _current_trace_id, _current_span_id

    tid = trace_id or _current_trace_id or new_trace_id()
    psid = parent_span_id if parent_span_id is not None else _current_span_id
    sid = uuid.uuid4().hex

    s = Span(
        name=name,
        trace_id=tid,
        span_id=sid,
        parent_span_id=psid,
        start_ns=time.time_ns(),
        attributes=dict(attributes or {}),
    )

    prev_tid, prev_sid = _current_trace_id, _current_span_id
    _current_trace_id, _current_span_id = tid, sid
    try:
        yield s
    except Exception as e:
        s.status = "ERROR"
        s.error = f"{type(e).__name__}: {e}"
        raise
    finally:
        s.end_ns = time.time_ns()
        _write_span(s)
        _current_trace_id, _current_span_id = prev_tid, prev_sid


def current_trace_id() -> str | None:
    return _current_trace_id


def record_metric(name: str, value: float = 1.0) -> None:
    with _lock:
        _metrics[name] = _metrics.get(name, 0.0) + value


def record_llm_call(duration_s: float, tokens_in: int, tokens_out: int) -> None:
    record_metric("agent_llm_calls_total", 1)
    record_metric("agent_llm_duration_seconds_sum", duration_s)
    record_metric("agent_llm_tokens_input", tokens_in)
    record_metric("agent_llm_tokens_output", tokens_out)
    cost = tokens_in / 1000 * COST_PER_1K_INPUT + tokens_out / 1000 * COST_PER_1K_OUTPUT
    record_metric("agent_cost_usd_total", cost)


def metrics_text() -> str:
    """Prometheus text exposition format."""
    with _lock:
        m = dict(_metrics)
    lines = [
        "# HELP agent_requests_total Total /chat requests",
        "# TYPE agent_requests_total counter",
        f"agent_requests_total {int(m['agent_requests_total'])}",
        f"agent_requests_ok {int(m['agent_requests_ok'])}",
        f"agent_requests_error {int(m['agent_requests_error'])}",
        "# HELP agent_llm_calls_total Total LLM calls",
        "# TYPE agent_llm_calls_total counter",
        f"agent_llm_calls_total {int(m['agent_llm_calls_total'])}",
        "# HELP agent_llm_duration_seconds_sum Sum of LLM call durations",
        "# TYPE agent_llm_duration_seconds_sum counter",
        f"agent_llm_duration_seconds_sum {m['agent_llm_duration_seconds_sum']:.3f}",
        "# HELP agent_llm_tokens_total Total tokens processed",
        "# TYPE agent_llm_tokens_total counter",
        "# HELP agent_ttft_seconds Time to first token (seconds)",
        "# TYPE agent_ttft_seconds summary",
        f"agent_ttft_seconds_sum {m.get('agent_ttft_seconds_sum', 0.0):.3f}",
        f"agent_ttft_seconds_count {int(m.get('agent_ttft_count', 0))}",
        "# HELP agent_llm_ttft_seconds Time to first chunk per LLM call",
        "# TYPE agent_llm_ttft_seconds summary",
        f"agent_llm_ttft_seconds_sum {m.get('agent_llm_ttft_seconds_sum', 0.0):.3f}",
        f"agent_llm_ttft_seconds_count {int(m.get('agent_llm_ttft_count', 0))}",
        f"agent_llm_retries_total {int(m.get('agent_llm_retries_total', 0))}",
        f"agent_budget_exceeded_total {int(m.get('agent_budget_exceeded_total', 0))}",
        f"agent_requests_cancelled {int(m.get('agent_requests_cancelled', 0))}",
        f"agent_requests_timeout {int(m.get('agent_requests_timeout', 0))}",
        f'agent_llm_tokens_total{{kind="input"}} {int(m["agent_llm_tokens_input"])}',
        f'agent_llm_tokens_total{{kind="output"}} {int(m["agent_llm_tokens_output"])}',
        "# HELP agent_tool_calls_total Total tool calls",
        "# TYPE agent_tool_calls_total counter",
        f"agent_tool_calls_total {int(m['agent_tool_calls_total'])}",
        f'agent_tool_calls_total{{status="ok"}} {int(m["agent_tool_calls_ok"])}',
        f'agent_tool_calls_total{{status="error"}} {int(m["agent_tool_calls_error"])}',
        "# HELP agent_rag_searches_total Total RAG searches",
        "# TYPE agent_rag_searches_total counter",
        f"agent_rag_searches_total {int(m['agent_rag_searches_total'])}",
        "# HELP agent_cost_usd_total Estimated LLM cost in USD",
        "# TYPE agent_cost_usd_total counter",
        f"agent_cost_usd_total {m['agent_cost_usd_total']:.6f}",
        "",
    ]
    return "\n".join(lines)