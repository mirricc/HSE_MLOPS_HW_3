def test_rag_returns_current_version(client, app_url):
    r = client.get(f"{app_url}/debug/search",
                   params={"q": "лимит Team", "tenant_id": "aurora",
                           "role": "user", "top_k": 12})
    hits = r.json()["hits"]
    doc_ids = [h["document_id"] for h in hits]
    assert "upload_limits" in doc_ids
    v = next(h["version"] for h in hits if h["document_id"] == "upload_limits")
    assert v == 2


def test_rag_tenant_isolation(client, app_url):
    r = client.get(f"{app_url}/debug/search",
                   params={"q": "публичные ссылки", "tenant_id": "borealis",
                           "role": "user", "top_k": 12})
    doc_ids = [h["document_id"] for h in r.json()["hits"]]
    assert "aurora_rules" not in doc_ids