def test_llm_fault_controlled(client, app_url):
    client.post(f"{app_url}/debug/fault", json={"mode": "llm_429_always", "count": 10})
    try:
        r = client.post(
            f"{app_url}/chat",
            json={"user_id": "alice", "session": "fault-s", "text": "Привет"},
            timeout=120,
        )
        assert r.status_code == 200
        body = r.json()
        assert body.get("error") == "llm_unavailable" or "недоступ" in body.get("text", "").lower()
    finally:
        client.post(f"{app_url}/debug/fault", json={"mode": None, "count": 0})
