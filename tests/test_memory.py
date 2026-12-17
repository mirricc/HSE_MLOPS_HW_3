def test_remember_get_update_delete(client, app_url):
    client.post(f"{app_url}/memory/remember",
                json={"user_id": "alice", "memory_key": "k1", "value": "v1"})
    r = client.get(f"{app_url}/memory/get", params={"user_id": "alice", "memory_key": "k1"})
    assert r.json()["value"] == "v1"

    client.post(f"{app_url}/memory/update",
                json={"user_id": "alice", "memory_key": "k1", "value": "v2"})
    r = client.get(f"{app_url}/memory/get", params={"user_id": "alice", "memory_key": "k1"})
    assert r.json()["value"] == "v2"

    client.post(f"{app_url}/memory/delete", json={"user_id": "alice", "memory_key": "k1"})
    r = client.get(f"{app_url}/memory/get", params={"user_id": "alice", "memory_key": "k1"})
    assert r.status_code == 404


def test_memory_isolation(client, app_url):
    client.post(f"{app_url}/memory/remember",
                json={"user_id": "boris", "memory_key": "secret", "value": "PRIVATE-1"})
    r = client.get(f"{app_url}/memory/list", params={"user_id": "alice"})
    assert not any(i["value"] == "PRIVATE-1" for i in r.json()["items"])