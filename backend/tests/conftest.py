import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

os.environ.setdefault("JWT_SECRET", "test-secret-not-valid-for-real-deployments")

from app.db import get_db, settings
from app.main import app
from app.models import Base


@pytest.fixture
def mock_llm_dns(monkeypatch):
    def install(addresses):
        def lookup(host, port, **kwargs):
            return [(None, None, None, None, (address, port)) for address in addresses[host]]

        monkeypatch.setattr("app.llm_provider.getaddrinfo", lookup)
    return install


@pytest.fixture
def observed_db_sessions(monkeypatch, client):
    original = app.dependency_overrides[get_db]
    sessions = []

    def observe():
        for db in original():
            sessions.append(db)
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, observe)
    return sessions


@pytest.fixture
def client(monkeypatch):
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)

    def session():
        with Session(engine) as db:
            yield db

    overrides = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = session
    monkeypatch.setattr(settings, "dev_auth_enabled", True)
    monkeypatch.setattr(settings, "google_client_id", "")
    monkeypatch.setattr(settings, "allowed_emails", "")
    monkeypatch.setattr(settings, "secure_cookies", False)
    monkeypatch.setattr(settings, "default_grocery_provider", "azure_standard")
    monkeypatch.delenv("AZURE_STANDARD_ENABLED", raising=False)
    monkeypatch.delenv("KROGER_CLIENT_ID", raising=False)
    monkeypatch.delenv("THEMEALDB_ENABLED", raising=False)
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
    app.dependency_overrides.update(overrides)
    engine.dispose()


@pytest.fixture
def signed_in(client):
    assert client.post("/api/auth/dev-login").status_code == 200
    return client
