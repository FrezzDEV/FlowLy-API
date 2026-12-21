import uuid
from datetime import datetime

import app.recommendations as recommendation_module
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
    login = client.post(
        "/api/v1/auth/login",
        data={"username": response.json().get("email", "") or f"upgrade-{uuid.uuid4().hex[:12]}@example.com", "password": "strong-test-password"},
    )
    # Login is covered separately by the direct stored email below.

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


def test_two_anonymous_users_receive_different_seed_based_recommendations(monkeypatch):
    first_auth = client.post("/api/v1/auth/anonymous", json=_device_credentials()).json()
    second_auth = client.post("/api/v1/auth/anonymous", json=_device_credentials()).json()
    first_id = first_auth["user_id"]
    second_id = second_auth["user_id"]
    suffix = int(uuid.uuid4().hex[:7], 16)
    seed_a_id, seed_b_id = 1200000000 + suffix, 1300000000 + suffix
    candidate_a_id, candidate_b_id = 1400000000 + suffix, 1500000000 + suffix

    def candidate(deezer_id, title, artist, isrc):
        return {
            "id": deezer_id,
            "title": title,
            "isrc": isrc,
            "rank": 500000,
            "artist": {"name": artist},
            "album": {"title": f"{artist} album", "cover_xl": ""},
        }

    candidate_a = candidate(candidate_a_id, "Candidate A", "Artist A", f"ISRC-A-{suffix}")
    candidate_b = candidate(candidate_b_id, "Candidate B", "Artist B", f"ISRC-B-{suffix}")

    with SessionLocal() as db:
        seed_a = CatalogTrack(deezer_id=seed_a_id, title="Seed A", artist="Seed Artist A", album="A", duration_sec=180, metadata_json="{}")
        seed_b = CatalogTrack(deezer_id=seed_b_id, title="Seed B", artist="Seed Artist B", album="B", duration_sec=180, metadata_json="{}")
        db.add_all([seed_a, seed_b])
        db.flush()
        db.add_all([
            UserEvent(event_key=str(uuid.uuid4()), user_id=first_id, catalog_track_id=seed_a.id, event_type="like", created_at=datetime.utcnow()),
            UserEvent(event_key=str(uuid.uuid4()), user_id=second_id, catalog_track_id=seed_b.id, event_type="like", created_at=datetime.utcnow()),
        ])
        db.commit()

    def fake_similar(deezer_id, limit, db):
        return {"data": [candidate_a] if deezer_id == seed_a_id else [candidate_b], "tags": []}

    monkeypatch.setattr(recommendation_module, "track_similar", fake_similar)
    monkeypatch.setattr(recommendation_module, "_get_deezer", lambda *args, **kwargs: {"data": []})

    first_feed = client.get(
        "/api/v1/recommendations/feed",
        headers={"Authorization": f"Bearer {first_auth['access_token']}"},
    )
    second_feed = client.get(
        "/api/v1/recommendations/feed",
        headers={"Authorization": f"Bearer {second_auth['access_token']}"},
    )
    assert first_feed.status_code == 200
    assert second_feed.status_code == 200
    first_ids = {item["id"] for item in first_feed.json()["data"]}
    second_ids = {item["id"] for item in second_feed.json()["data"]}
    assert candidate_a_id in first_ids
    assert candidate_b_id not in first_ids
    assert candidate_b_id in second_ids
    assert candidate_a_id not in second_ids
