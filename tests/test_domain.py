def test_identity(client, domain):
    r = client.get(f"{domain}/identities/alice")
    assert r.status_code == 200
    assert r.json()["tenant_id"] == "aurora"


def test_account_isolation(client, domain):
    r = client.get(f"{domain}/accounts/borealis", params={"user_id": "alice"})
    assert r.status_code == 403


def test_ticket_isolation(client, domain):
    # чужой тикет недоступен обычному пользователю
    r = client.get(f"{domain}/tickets/T200", params={"user_id": "alice"})
    assert r.status_code == 404
    # оператор aurora не может читать тикет borealis
    r = client.get(f"{domain}/tickets/T200", params={"user_id": "olga"})
    assert r.status_code == 404
    # оператор читает обращения своей организации
    r = client.get(f"{domain}/tickets/T100", params={"user_id": "olga"})
    assert r.status_code == 200
    assert r.json()["tenant_id"] == "aurora"
    # пользователь видит своё обращение
    r = client.get(f"{domain}/tickets/T100", params={"user_id": "alice"})
    assert r.status_code == 200


def test_create_ticket_idempotent(client, domain):
    body = {"user_id": "alice", "service_id": "upload", "subject": "test"}
    headers = {"Idempotency-Key": "pytest-domain-1"}
    r1 = client.post(f"{domain}/tickets", json=body, headers=headers)
    r2 = client.post(f"{domain}/tickets", json=body, headers=headers)
    assert r1.status_code == 201
    assert r2.status_code == 200
    assert r1.json()["ticket_id"] == r2.json()["ticket_id"]