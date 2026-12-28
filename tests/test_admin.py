from uuid import uuid4

from fastapi.testclient import TestClient

from app.account_library import Library
from app.config import settings
from app.db import SessionLocal
from app.main import app

client = TestClient(app)
TOKEN = "t" * 40
AUTH = {"Authorization": "Bearer " + TOKEN}


def stats():
    return client.get("/api/v2/admin/stats", headers=AUTH).json()


def test_admin_is_closed_without_valid_token(monkeypatch):
    monkeypatch.setattr(settings, "admin_token", "")
    assert client.get("/api/v2/admin/stats", headers=AUTH).status_code == 503
    monkeypatch.setattr(settings, "admin_token", TOKEN)
    assert client.get("/api/v2/admin/stats").status_code == 401
    assert client.get("/api/v2/admin/accounts", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_admin_counts_local_firebase_and_guests(monkeypatch):
    monkeypatch.setattr(settings, "admin_token", TOKEN)
    before = stats()
    name = "admin_" + uuid4().hex[:12]
    assert client.post("/api/v1/auth/register", json={
        "username": name, "email": f"{name}@example.com", "password": "password-123456"}).status_code == 201
    assert client.post("/api/v1/auth/anonymous", json={
        "device_id": str(uuid4()), "device_secret": "s" * 40}).status_code == 200
    with SessionLocal() as db:
        db.add(Library(uid=uuid4().hex, contents={}))
        db.commit()

    after = stats()
    assert after["accounts"] == before["accounts"] + 2
    assert after["verified"] == before["verified"] + 1
    assert after["guests"] == before["guests"] + 1
    assert len(after["days"]) == 30

    rows = client.get("/api/v2/admin/accounts", headers=AUTH).json()["data"]
    row = next(r for r in rows if r["username"] == name)
    assert set(row) == {"id", "username", "created_at", "last_seen_at", "online", "verified"}
