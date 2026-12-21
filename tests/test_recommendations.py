import uuid

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.main import app
from app.db import SessionLocal
from app.models import AnonymousDevice, User
from app.music_models import CatalogTrack
from app.recommendations import _event_signal
from app.models import UserEvent

client = TestClient(app)


def _device_credentials():
    return {"device_id": str(uuid.uuid4()), "device_secret": uuid.uuid4().hex + uuid.uuid4().hex}


def test_anonymous_profile_is_created_and_reused():
    credentials = _device_credentials()
    first = client.post("/api/v1/auth/anonymous", json=credentials)
    assert first.status_code == 200
    payload = first.json()
    assert payload["is_anonymous"] is True
    assert payload["user_id"] > 0
    assert payload["access_token"]

    second = client.post("/api/v1/auth/anonymous", json=credentials)
    assert second.status_code == 200
    assert second.json()["user_id"] == payload["user_id"]


def test_anonymous_device_rejects_wrong_secret():
    credentials = _device_credentials()
    assert client.post("/api/v1/auth/anonymous", json=credentials).status_code == 200
    wrong = {**credentials, "device_secret": uuid.uuid4().hex + uuid.uuid4().hex}
    assert client.post("/api/v1/auth/anonymous", json=wrong).status_code == 401


def test_anonymous_profile_can_be_upgraded_without_changing_user_id():
    credentials = _device_credentials()
    created = client.post("/api/v1/auth/anonymous", json=credentials)
    token = created.json()["access_token"]
    user_id = created.json()["user_id"]
    response = client.post(
        "/api/v1/auth/upgrade",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "email": f"upgrade-{uuid.uuid4().hex[:12]}@example.com",
            "username": f"upgrade_{uuid.uuid4().hex[:12]}",
            "password": "strong-test-password",
        },
    )
    assert response.status_code == 200
    assert response.json()["user_id"] == user_id
    assert response.json()["history_preserved"] is True

    with SessionLocal() as db:
        user = db.get(User, user_id)
        device = db.scalar(select(AnonymousDevice).where(AnonymousDevice.user_id == user_id))
        assert user is not None and user.email.endswith("@example.com")
        assert device is not None


def test_event_batch_is_idempotent_and_updates_taste_profile():
    credentials = _device_credentials()
    auth = client.post("/api/v1/auth/anonymous", json=credentials)
    headers = {"Authorization": f"Bearer {auth.json()['access_token']}"}
    deezer_id = 900000000 + int(uuid.uuid4().hex[:7], 16)
    with SessionLocal() as db:
        db.add(CatalogTrack(
            deezer_id=deezer_id,
            title="FlowLy Test Song",
            artist="FlowLy Test Artist",
            album="Test Album",
            duration_sec=180,
            metadata_json="{}",
        ))
        db.commit()

    event_id = str(uuid.uuid4())
    body = {"events": [{
        "event_id": event_id,
        "deezer_id": deezer_id,
        "event_type": "complete",
        "source": "youtube",
        "played_ms": 180000,
        "duration_ms": 180000,
        "occurred_at": "2026-12-21T09:30:00Z",
    }]}
    first = client.post("/api/v1/events/batch", headers=headers, json=body)
    assert first.status_code == 200
    assert first.json()["accepted"] == 1
    assert first.json()["processed_event_ids"] == [event_id]
    assert first.json()["unknown_event_ids"] == []
    second = client.post("/api/v1/events/batch", headers=headers, json=body)
    assert second.status_code == 200
    assert second.json()["duplicates"] == 1
    assert second.json()["processed_event_ids"] == [event_id]

    profile = client.get("/api/v1/me/taste-profile", headers=headers)
    assert profile.status_code == 200
    assert profile.json()["events_count"] >= 1
    assert profile.json()["top_artists"][0]["name"] == "flowly test artist"


def test_event_signal_uses_completion_ratio_and_skip_penalty():
    complete = UserEvent(event_type="complete", played_ms=90000, duration_ms=180000)
    short_skip = UserEvent(event_type="skip", played_ms=5000, duration_ms=180000)
    assert _event_signal(complete) > 0
    assert _event_signal(short_skip) < 0
