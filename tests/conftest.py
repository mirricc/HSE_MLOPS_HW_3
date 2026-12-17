import os
import httpx
import pytest

DOMAIN_URL = os.getenv("DOMAIN_URL", "http://localhost:8001")
APP_URL = os.getenv("APP_URL", "http://localhost:8000")


@pytest.fixture
def domain():
    return DOMAIN_URL


@pytest.fixture
def app_url():
    return APP_URL


@pytest.fixture
def client():
    with httpx.Client(timeout=30) as c:
        yield c


@pytest.fixture(autouse=True)
def reset_state(client, domain):
    try:
        client.post(f"{domain}/reset")
    except Exception:
        pass
    try:
        client.post(f"{APP_URL}/memory/reset", json={})
        client.post(f"{APP_URL}/proposal/reset")
    except Exception:
        pass
    yield