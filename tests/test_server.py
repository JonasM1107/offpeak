"""The web API for Vercel (server/main.py). No real database and no network: the database
address is set per test, and an unreachable one points at a closed local port."""

import os

import pytest
from fastapi.testclient import TestClient

from offpeak import db
from server.main import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def fresh_engines():
    db.get_engine.cache_clear()  # each test gets the database address it sets
    yield
    db.get_engine.cache_clear()


def test_health_without_a_database(monkeypatch):
    monkeypatch.setattr(db, "database_url", lambda: None)
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "database": "not configured"}


def test_a_database_that_is_down_is_an_answer_not_a_crash(monkeypatch):
    # port 1 on this machine: nothing listens there, the connection is refused at once
    url = "postgresql://user:pw@127.0.0.1:1/none?connect_timeout=2"
    monkeypatch.setattr(db, "database_url", lambda: url)
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "database": "unreachable"}


def test_health_with_a_real_database(monkeypatch):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set")
    monkeypatch.setattr(db, "database_url", lambda: url)
    assert client.get("/api/health").json()["database"] == "reachable"


def test_the_placeholder_page_is_served_and_unknown_api_paths_are_404():
    page = client.get("/")
    assert page.status_code == 200 and "offpeak" in page.text and "/api/health" in page.text
    assert client.get("/api/nothing-here").status_code == 404


def test_no_schema_pages_are_public():
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404, path
