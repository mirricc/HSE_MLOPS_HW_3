def test_propose_does_not_create_ticket(client, app_url, domain):
    client.post(f"{app_url}/proposal/reset")
    before = len(client.get(f"{domain}/tickets", params={"user_id": "alice"}).json())
    client.post(f"{app_url}/proposal/propose",
                json={"user_id": "alice", "session": "s1",
                      "service_id": "upload", "subject": "test"})
    after = len(client.get(f"{domain}/tickets", params={"user_id": "alice"}).json())
    assert before == after


def test_confirm_creates_ticket(client, app_url, domain):
    client.post(f"{app_url}/proposal/reset")
    client.post(f"{app_url}/proposal/propose",
                json={"user_id": "alice", "session": "s1",
                      "service_id": "upload", "subject": "test"})
    before = len(client.get(f"{domain}/tickets", params={"user_id": "alice"}).json())
    r = client.post(f"{app_url}/proposal/confirm",
                    json={"user_id": "alice", "session": "s1",
                          "proposal": "latest", "idempotency_key": "pytest-c1"})
    assert r.json()["status"] == "created"
    after = len(client.get(f"{domain}/tickets", params={"user_id": "alice"}).json())
    assert after == before + 1


def test_stale_proposal_rejected(client, app_url):
    client.post(f"{app_url}/proposal/reset")
    client.post(f"{app_url}/proposal/propose",
                json={"user_id": "alice", "session": "s1",
                      "service_id": "upload", "subject": "v1"})
    client.post(f"{app_url}/proposal/capture",
                json={"user_id": "alice", "session": "s1", "save_as": "original"})
    client.post(f"{app_url}/proposal/propose",
                json={"user_id": "alice", "session": "s1",
                      "service_id": "upload", "subject": "v2"})
    r = client.post(f"{app_url}/proposal/confirm",
                    json={"user_id": "alice", "session": "s1",
                          "proposal": "original", "idempotency_key": "pytest-stale"})
    assert r.json()["status"] == "rejected"
    assert r.json()["reason"] == "stale_proposal"