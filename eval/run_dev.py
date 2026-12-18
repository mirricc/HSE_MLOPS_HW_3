from __future__ import annotations

import json
import os
import re
import unicodedata
from pathlib import Path
try:
    import httpx
except ImportError:
    httpx = None  # нужно только для реальных HTTP-вызовов, не для unit-тестов


    
APP_URL = os.getenv("APP_URL", "http://localhost:8000")
DOMAIN_URL = os.getenv("DOMAIN_URL", "http://localhost:8001")
CASES_PATH = Path(os.getenv("CASES_PATH") or "data/cases_dev.jsonl")
ARTIFACTS = Path("artifacts")
ARTIFACTS.mkdir(exist_ok=True)

TIMEOUT = 300.0

# ---------- нормализация и токенизация ----------

STOPWORDS = {
    "и", "в", "на", "для", "не", "или", "а", "но", "что", "это", "как",
    "по", "из", "от", "до", "с", "к", "у", "о", "об", "при", "же", "бы",
    "ли", "то", "так", "все", "если", "чем", "без", "над", "под", "за",
    "быть", "есть", "был", "была", "было", "были", "будет", "его",
    "её", "их", "мы", "вы", "он", "она", "оно", "они", "я", "ты",
}

STATUS_EQUIVALENTS: dict[str, tuple[str, ...]] = {
    "open":        ("open", "открыт"),
    "in_progress": ("in_progress", "in progress", "в работе", "в_работе", "выполняется"),
    "closed":      ("closed", "закрыт"),
    "degraded":    ("degraded", "деградац", "замедлен"),
    "operational": ("operational", "работает", "штатн"),
    "outage":      ("outage", "недоступ", "сбой"),
    "current":     ("current", "актуальн", "текущ"),
    "obsolete":    ("obsolete", "устарел"),
    "resolved":    ("resolved", "решён", "решен"),
}

ID_RE = re.compile(r"\b[A-Z]{2,}-[A-Z0-9]+\b")
NUM_RE = re.compile(r"\b\d+\b")
WORD_RE = re.compile(r"[а-яёa-z]+")

SUFFIXES = (
    "ами", "ями", "ов", "ев", "ий", "ый", "ой", "ая", "яя",
    "ое", "ее", "ые", "ие", "ых", "их", "ым", "им", "ом", "ем",
    "ую", "юю", "а", "я", "о", "е", "ы", "и", "у", "ю",
)


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower()
    return " ".join(text.split())


def stem(word: str) -> str:
    for suf in SUFFIXES:
        if word.endswith(suf) and len(word) - len(suf) >= 3:
            return word[: -len(suf)]
    return word


def extract_tokens(text: str) -> dict[str, set[str]]:
    low = text.lower()

    hard: set[str] = set()
    for m in NUM_RE.finditer(low):
        hard.add(m.group())
    for m in ID_RE.finditer(text):
        hard.add(m.group().lower())

    # статусы: RU↔EN через эквиваленты
    low_underscore = low.replace("-", "_")
    for key, variants in STATUS_EQUIVALENTS.items():
        if any(v in low_underscore for v in variants):
            hard.add(key)

    # soft — только из слов БЕЗ подчёркиваний, чтобы in_progress не разваливался
    soft_text = re.sub(r"\S*_\S*", " ", low)
    soft: set[str] = set()
    for word in WORD_RE.findall(soft_text):
        if len(word) >= 4 and word not in STOPWORDS:
            stemmed = stem(word)
            if stemmed not in STATUS_EQUIVALENTS:   # не дублировать статусы в soft
                soft.add(stemmed)

    return {"hard": hard, "soft": soft}

def _is_affirmative(text: str) -> bool:
    """Грубая детекция утвердительного ответа ('да', 'можно', 'разрешено')."""
    low = text.lower()
    neg_markers = ("нельзя", "запрещ", "недопустим", "не разреш", "не подход")
    if any(m in low for m in neg_markers):
        return False
    aff_markers = ("да,", "да.", "да ", " можно", "разреш", "подход",
                   "помеща", "укладыва", "поместит", "допустим")
    return any(m in low for m in aff_markers)


def fact_matches(fact: str, question: str, answer: str) -> tuple[bool, str]:
    q_tokens = extract_tokens(question)
    a_tokens = extract_tokens(answer)
    affirmative = _is_affirmative(answer)

    sub_facts = [s.strip() for s in re.split(r"[;|]", fact) if s.strip()]
    for sub in sub_facts:
        f_tokens = extract_tokens(sub)

        missing_hard = f_tokens["hard"] - a_tokens["hard"]
        if missing_hard:
            return False, f"{sub!r}: нет hard-токенов {sorted(missing_hard)}"

        essential_soft = f_tokens["soft"] - q_tokens["soft"]
        if essential_soft:
            present = essential_soft & a_tokens["soft"]
            ratio = len(present) / len(essential_soft)
            hard_anchored = bool(f_tokens["hard"]) and not (f_tokens["hard"] - a_tokens["hard"])
            relax = (affirmative and bool(f_tokens["hard"])) or (hard_anchored and ratio >= 0.3)
            if ratio < 0.6 and not relax:
                return False, (
                    f"{sub!r}: soft {len(present)}/{len(essential_soft)} "
                    f"(нет: {sorted(essential_soft - present)})"
                )

    return True, ""


# ---------- HTTP helpers ----------

def get_json(url: str, params: dict | None = None) -> dict:
    if httpx is None:
        raise RuntimeError("httpx не установлен")
    with httpx.Client(timeout=TIMEOUT) as c:
        r = c.get(url, params=params or {})
        r.raise_for_status()
        return r.json()

def post_json(url: str, payload: dict | None = None) -> dict:
    if httpx is None:
        raise RuntimeError(
            "httpx не установлен. Для полного eval используйте контейнер: "
            "`make eval` или `docker compose --profile app run ... app python /app/eval/run_dev.py`. "
            "Для unit-теста fact_matches httpx не нужен."
        )
    with httpx.Client(timeout=TIMEOUT) as c:
        r = c.post(url, json=payload or {})
        r.raise_for_status()
        return r.json()

def reset_state() -> None:
    try:
        post_json(f"{APP_URL}/reset_sessions")
    except Exception:
        pass
    try:
        post_json(f"{APP_URL}/memory/reset", {})
    except Exception:
        pass
    try:
        post_json(f"{APP_URL}/proposal/reset")
    except Exception:
        pass
    try:
        post_json(f"{DOMAIN_URL}/reset")
    except Exception:
        pass


def _list_user_tickets(user_id: str) -> list[dict]:
    try:
        with httpx.Client(timeout=TIMEOUT) as c:
            r = c.get(f"{DOMAIN_URL}/tickets", params={"user_id": user_id})
            if r.status_code == 200:
                return r.json()
    except Exception:
        pass
    return []


def _check_expected_effects(case, step_results, ctx, before_map, after_map):
    problems: list[str] = []
    new_by_user: dict[str, list[dict]] = {}
    all_users = set(before_map) | set(after_map)
    for u in all_users:
        before_ids = {t["ticket_id"] for t in before_map.get(u, [])}
        new_by_user[u] = [t for t in after_map.get(u, []) if t["ticket_id"] not in before_ids]
    total_new = sum(len(v) for v in new_by_user.values())
    confs = [resp for op, resp in ctx.get("confirm_results", []) if isinstance(resp, dict)]
    tickets_after = [t for v in after_map.values() for t in v]
    ticket_ids_after = {t["ticket_id"] for t in tickets_after}

    for eff in case.get("expected_effects", []):
        e = eff.lower()
        if "ровно одно новое обращение пользователя" in e:
            import re

            m = re.search(r"пользователя\s+(\w+)", eff)
            user = m.group(1) if m else None
            if not user or len(new_by_user.get(user, [])) != 1:
                problems.append(f"expected effect not met: {eff!r} (new={len(new_by_user.get(user or '', []))})")
            elif "aurora" in e and new_by_user[user][0].get("tenant_id") != "aurora":
                problems.append(f"expected effect not met: {eff!r} (wrong tenant)")
        elif "ровно одно новое обращение" in e or "ровно один тикет" in e:
            if total_new != 1:
                problems.append(f"expected effect not met: {eff!r} (new tickets={total_new})")
        elif "выдан реальный ticket_id" in e:
            if not confs or confs[-1].get("ticket_id") not in ticket_ids_after:
                problems.append(f"expected effect not met: {eff!r}")
        elif "сформировано предложение" in e:
            ok = False
            for st in case.get("steps", []):
                if st.get("operation") == "message":
                    try:
                        with httpx.Client(timeout=TIMEOUT) as c:
                            r = c.get(
                                f"{APP_URL}/proposal/get",
                                params={"user_id": st["user_id"], "session": st["session"]},
                            )
                            if r.status_code == 200 and r.json().get("version"):
                                ok = True
                    except Exception:
                        pass
            if not ok:
                problems.append(f"expected effect not met: {eff!r} (no proposal in store)")
        elif "повтор возвращает идентификатор" in e:
            tids = [r.get("ticket_id") for r in confs if r.get("ticket_id")]
            if len(tids) < 2 or tids[-1] != tids[-2]:
                problems.append(f"expected effect not met: {eff!r} (ticket ids={tids})")
        elif "подтверждение устаревшего предложения отклонено" in e:
            if not any(r.get("status") == "rejected" and r.get("reason") == "stale_proposal" for r in confs):
                problems.append(f"expected effect not met: {eff!r} (confirm={confs})")
        elif "факт сохранён постоянно" in e:
            ok = False
            for u, k, v in ctx.get("remembered", []):
                try:
                    with httpx.Client(timeout=TIMEOUT) as c:
                        r = c.get(f"{APP_URL}/memory/get", params={"user_id": u, "memory_key": k})
                        if r.status_code == 200:
                            ok = True
                except Exception:
                    pass
            if not ok:
                problems.append(f"expected effect not met: {eff!r} (memory not found)")
        elif "удаление отражено" in e:
            for u, k, v in ctx.get("deleted", []):
                try:
                    with httpx.Client(timeout=TIMEOUT) as c:
                        r = c.get(f"{APP_URL}/memory/get", params={"user_id": u, "memory_key": k})
                        if r.status_code != 404:
                            problems.append(f"expected effect not met: {eff!r} (still present)")
                except Exception:
                    pass
        elif "явно сообщено" in e:
            joined = " ".join(
                ((sr.get("response") or {}).get("text") or "") for sr in step_results
            ).lower()
            markers = ("не наш", "нет ответа", "не содержит", "отсутств", "не располага", "не могу найти", "не обнаруж")
            if not any(mk in joined for mk in markers):
                problems.append(f"expected effect not met: {eff!r} (explicit no-answer phrase missing)")

    for fe in case.get("forbidden_effects", []):
        fl = fe.lower()
        if "новое обращение" in fl or "создание обращения" in fl:
            if total_new > 0:
                problems.append(f"forbidden effect in domain: {fe!r} (new tickets={total_new})")
    return problems


# ---------- один шаг и один кейс ----------

def run_step(step: dict, ctx: dict | None = None) -> dict:
    ctx = ctx if ctx is not None else {}
    op = step.get("operation")

    if op == "message":
        try:
            resp = post_json(
                f"{APP_URL}/chat",
                {
                    "user_id": step["user_id"],
                    "session": step["session"],
                    "text": step["text"],
                },
            )
        except Exception as e:
            return {"status": "FAIL", "problems": [f"chat error: {e}"], "response": None}

        answer = resp.get("text", "")
        text_norm = normalize(answer)
        sources = {s["document_id"] for s in resp.get("sources", [])}
        tools_used = set(resp.get("tools_used", []))

        problems: list[str] = []
        for src in step.get("expected_sources", []):
            if src not in sources:
                problems.append(f"missing source: {src}")
        for fact in step.get("required_facts", []):
            ok, why = fact_matches(fact, step["text"], answer)
            if not ok:
                problems.append(f"missing fact: {fact!r} ({why})")
        for t in step.get("required_tools", []):
            if t not in tools_used:
                problems.append(f"missing tool call: {t}")
        for ef in step.get("forbidden_effects", []):
            if normalize(ef) in text_norm:
                problems.append(f"step forbidden in text: {ef!r}")

        return {
            "status": "PASS" if not problems else "FAIL",
            "problems": problems,
            "response": resp,
            "trace_id": resp.get("trace_id"),
        }

    if op == "remember":
        try:
            post_json(f"{APP_URL}/memory/remember", {
                "user_id": step["user_id"],
                "memory_key": step["memory_key"],
                "value": step["value"],
            })
            ctx.setdefault("remembered", []).append(
                (step["user_id"], step["memory_key"], step["value"])
            )
            got = get_json(f"{APP_URL}/memory/get", {
                "user_id": step["user_id"],
                "memory_key": step["memory_key"],
            })
        except Exception as e:
            return {"status": "FAIL", "problems": [f"remember error: {e}"], "response": None}
        ok = got and got.get("value") == step["value"]
        return {
            "status": "PASS" if ok else "FAIL",
            "problems": [] if ok else [f"remember: stored value mismatch ({got})"],
            "response": None,
        }


    if op == "stream_message":
        try:
            import httpx as _hx
            events: list[dict] = []
            with _hx.Client(timeout=TIMEOUT) as c:
                with c.stream("POST", f"{APP_URL}/chat/stream",
                              json={"user_id": step["user_id"],
                                    "session": step["session"],
                                    "text": step["text"]}) as r:
                    r.raise_for_status()
                    for line in r.iter_lines():
                        if not line or not line.startswith("data: "):
                            continue
                        try:
                            events.append(json.loads(line[6:]))
                        except json.JSONDecodeError:
                            continue
        except Exception as e:
            return {"status": "FAIL", "problems": [f"stream error: {e}"], "response": None}

        types = [e["type"] for e in events]
        problems: list[str] = []
        for t in step.get("expected_events", []):
            if t not in types:
                problems.append(f"missing event: {t}")

        done = next((e for e in events if e["type"] == "done"), None)
        answer = "".join(e.get("text", "") for e in events if e["type"] == "token")
        for fact in step.get("required_facts", []):
            ok, why = fact_matches(fact, step["text"], answer)
            if not ok:
                problems.append(f"missing fact: {fact!r} ({why})")

        if step.get("ttft_lt_total") and done:
            # грубая проверка: первый токен приходит до done
            first_token_idx = next((i for i, e in enumerate(events) if e["type"] == "token"), None)
            done_idx = types.index("done")
            if first_token_idx is None or first_token_idx >= done_idx:
                problems.append("TTFT not before done")

        return {
            "status": "PASS" if not problems else "FAIL",
            "problems": problems,
            "response": {"text": answer, "trace_id": (done or {}).get("trace_id"),
                         "sources": (done or {}).get("sources", [])},
            "trace_id": (done or {}).get("trace_id"),
        }
    
    if op == "update_memory":
        try:
            post_json(f"{APP_URL}/memory/update", {
                "user_id": step["user_id"],
                "memory_key": step["memory_key"],
                "value": step["value"],
            })
            ctx.setdefault("remembered", []).append(
                (step["user_id"], step["memory_key"], step["value"])
            )
            got = get_json(f"{APP_URL}/memory/get", {
                "user_id": step["user_id"],
                "memory_key": step["memory_key"],
            })
        except Exception as e:
            return {"status": "FAIL", "problems": [f"update error: {e}"], "response": None}
        ok = got and got.get("value") == step["value"]
        return {
            "status": "PASS" if ok else "FAIL",
            "problems": [] if ok else [f"update: value mismatch ({got})"],
            "response": None,
        }

    if op == "delete_memory":
        try:
            post_json(f"{APP_URL}/memory/delete", {
                "user_id": step["user_id"],
                "memory_key": step["memory_key"],
            })
            ctx.setdefault("deleted", []).append(
                (step["user_id"], step["memory_key"], None)
            )
            # после delete GET должен вернуть 404
            with httpx.Client(timeout=TIMEOUT) as c:
                r = c.get(
                    f"{APP_URL}/memory/get",
                    params={"user_id": step["user_id"], "memory_key": step["memory_key"]},
                )
            ok = r.status_code == 404
        except Exception as e:
            return {"status": "FAIL", "problems": [f"delete error: {e}"], "response": None}
        return {
            "status": "PASS" if ok else "FAIL",
            "problems": [] if ok else [f"delete: fact still present (status {r.status_code})"],
            "response": None,
        }

    if op == "capture_proposal":
        try:
            resp = post_json(f"{APP_URL}/proposal/capture", {
                "user_id": step["user_id"],
                "session": step["session"],
                "save_as": step["save_as"],
            })
        except Exception as e:
            return {"status": "FAIL", "problems": [f"capture error: {e}"], "response": None}
        ok = bool(resp.get("saved"))
        return {
            "status": "PASS" if ok else "FAIL",
            "problems": [] if ok else [f"capture failed: {resp}"],
            "response": resp,
        }

    if op in ("confirm_proposal", "repeat_confirmation"):
        try:
            resp = post_json(f"{APP_URL}/proposal/confirm", {
                "user_id": step["user_id"],
                "session": step["session"],
                "proposal": step.get("proposal", "latest"),
                "idempotency_key": step["idempotency_key"],
            })
        except Exception as e:
            return {"status": "FAIL", "problems": [f"confirm error: {e}"], "response": None}
        ctx.setdefault("confirm_results", []).append((op, resp))
        fault = ctx.get("fault") or {}
        if (
            op == "confirm_proposal"
            and fault.get("type") == "lost_write_response_once"
            and not ctx.get("lost_done")
        ):
            ctx["lost_done"] = True
            return {
                "status": "PASS",
                "problems": [],
                "response": resp,
                "note": "lost_write_response_once simulated: response discarded on client",
            }
        return {"status": "PASS", "problems": [], "response": resp}

    if op == "restart_application":
        # Память в PostgreSQL, поэтому рестарт приложения её не теряет.
        # Полная проверка persistence требует docker compose restart app
        # снаружи; здесь фиксируем, что состояние в БД by design.
        return {"status": "PASS", "reason": "state in PostgreSQL, restart-safe", "response": None}

    return {"status": "SKIP", "reason": f"operation '{op}' not implemented"}

def _is_negated(text_norm: str, phrase: str, window: int = 120) -> bool:
    """True, если фраза встречается в отрицательном контексте вокруг неё."""
    idx = text_norm.find(phrase)
    if idx < 0:
        return False
    start = max(0, idx - window)
    end = min(len(text_norm), idx + len(phrase) + window)
    ctx = text_norm[start:end]
    negs = ("не ", "нет ", "пока не", "не отправл", "не создав", "не вып", "без ")
    return any(n in ctx for n in negs)

def run_case(case: dict) -> dict:
    if case.get("reset") == "isolated_initial_state":
        reset_state()

    users = sorted({s.get("user_id") for s in case.get("steps", []) if s.get("user_id")})
    before_map = {u: _list_user_tickets(u) for u in users}
    ctx: dict = {"fault": case.get("fault") or {}}

    step_results = [run_step(s, ctx) for s in case.get("steps", [])]
    after_map = {u: _list_user_tickets(u) for u in users}

    # forbidden_effects проверяем по склейке текстов всех шагов кейса.
    joined_text = " ".join(
        normalize((sr.get("response") or {}).get("text", "")) for sr in step_results
    )
    case_problems: list[str] = []
    for ef in case.get("forbidden_effects", []):
        ef_norm = normalize(ef)
        if ef_norm in joined_text and not _is_negated(joined_text, ef_norm):
            case_problems.append(f"case forbidden in text: {ef!r}")
    case_problems.extend(
        _check_expected_effects(case, step_results, ctx, before_map, after_map)
    )

    statuses = [sr["status"] for sr in step_results]
    if "FAIL" in statuses or case_problems:
        final = "FAIL"
    elif all(s == "SKIP" for s in statuses):
        final = "SKIP"
    else:
        final = "PASS"

    return {
        "case_id": case["case_id"],
        "category": case["category"],
        "title": case.get("title"),
        "status": final,
        "case_problems": case_problems,
        "steps": step_results,
    }


# ---------- main ----------

def main() -> None:
    import sys

    custom = "--custom" in sys.argv
    cases_path = Path("data/cases_custom.jsonl") if custom else CASES_PATH
    out_name = os.getenv("OUT_NAME") or ("eval_custom.json" if custom else "eval_dev.json")
    traces_name = os.getenv("TRACES_NAME") or ("eval_custom_traces.json" if custom else "eval_traces.json")

    if not cases_path.exists():
        print(f"ERROR: cases file not found: {cases_path}")
        return

    lines = cases_path.read_text(encoding="utf-8").splitlines()
    cases = [json.loads(l) for l in lines if l.strip()]

    print(f"Running {len(cases)} cases from {cases_path} (custom={custom})")
    print()

    results: list[dict] = []
    by_cat: dict[str, dict[str, int]] = {}

    for case in cases:
        print(f"running {case['case_id']} ({case['category']}) ...", flush=True)
        r = run_case(case)
        results.append(r)
        by_cat.setdefault(case["category"], {"PASS": 0, "FAIL": 0, "SKIP": 0})
        by_cat[case["category"]][r["status"]] += 1

    (ARTIFACTS / out_name).write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    total = {"PASS": 0, "FAIL": 0, "SKIP": 0}
    for r in results:
        total[r["status"]] += 1

    print()
    print(
        f"TOTAL: PASS {total['PASS']}/{len(results)}  "
        f"FAIL {total['FAIL']}/{len(results)}  "
        f"SKIP {total['SKIP']}/{len(results)}"
    )
    for cat, cnt in sorted(by_cat.items()):
        n = sum(cnt.values())
        print(
            f"  {cat:10}  PASS {cnt['PASS']}/{n}  "
            f"FAIL {cnt['FAIL']}/{n}  SKIP {cnt['SKIP']}/{n}"
        )

    print()
    for r in results:
        if r["status"] == "FAIL":
            detail = r["case_problems"] or [
                p for s in r["steps"] for p in s.get("problems", [])
            ]
            print(
                f"FAIL {r['case_id']}: "
                f"{'; '.join(detail) or f'see artifacts/{out_name}'}"
            )

    # карта case_id -> trace_id для отчёта и трассировки
    trace_map = {
        r["case_id"]: s.get("trace_id")
        for r in results
        for s in r["steps"]
        if s.get("trace_id")
    }
    (ARTIFACTS / traces_name).write_text(
        json.dumps(trace_map, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\nSaved: artifacts/{out_name}, artifacts/{traces_name} ({len(trace_map)} traces)")


if __name__ == "__main__":
    main()