import uuid
from datetime import datetime

import app.recommendations as recommendation_module
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.main import app
from app.db import SessionLocal
from app.models import AnonymousDevice, User, UserDiscoveryPreferences
from app.music_models import CatalogTrack
from app.recommendations import _event_signal
from app.models import UserEvent

client = TestClient(app)


@pytest.fixture(autouse=True)
def _no_live_youtube_search(monkeypatch):
    monkeypatch.setattr(recommendation_module, "_youtube_search", lambda query, limit: [])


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
    email = f"upgrade-{uuid.uuid4().hex[:12]}@example.com"
    username = f"upgrade_{uuid.uuid4().hex[:12]}"
    response = client.post(
        "/api/v1/auth/upgrade",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "email": email,
            "username": username,
            "password": "strong-test-password",
        },
    )
    assert response.status_code == 200
    assert response.json()["user_id"] == user_id
    assert response.json()["history_preserved"] is True

    login = client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": "strong-test-password"},
    )
    assert login.status_code == 200
    assert login.json()["access_token"]

    with SessionLocal() as db:
        user = db.get(User, user_id)
        device = db.scalar(select(AnonymousDevice).where(AnonymousDevice.user_id == user_id))
        assert user is not None and user.email == email
        assert user.username == username
        assert device is None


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


def test_existing_account_login_merges_anonymous_device_history():
    guest_credentials = _device_credentials()
    guest_auth = client.post("/api/v1/auth/anonymous", json=guest_credentials).json()
    deezer_id = 1600000000 + int(uuid.uuid4().hex[:7], 16)
    with SessionLocal() as db:
        db.add(CatalogTrack(
            deezer_id=deezer_id,
            title="Guest History Track",
            artist="Guest History Artist",
            album="Guest Album",
            duration_sec=200,
            metadata_json="{}",
        ))
        db.commit()

    event_id = str(uuid.uuid4())
    event_response = client.post(
        "/api/v1/events/batch",
        headers={"Authorization": f"Bearer {guest_auth['access_token']}"},
        json={"events": [{
            "event_id": event_id,
            "deezer_id": deezer_id,
            "event_type": "like",
            "played_ms": 200000,
            "duration_ms": 200000,
        }]},
    )
    assert event_response.status_code == 200
    assert event_response.json()["accepted"] == 1

    target_credentials = _device_credentials()
    target_guest = client.post("/api/v1/auth/anonymous", json=target_credentials).json()
    email = f"merge-{uuid.uuid4().hex[:12]}@example.com"
    username = f"merge_{uuid.uuid4().hex[:12]}"
    upgraded = client.post(
        "/api/v1/auth/upgrade",
        headers={"Authorization": f"Bearer {target_guest['access_token']}"},
        json={"email": email, "username": username, "password": "strong-test-password"},
    )
    assert upgraded.status_code == 200
    account_login = client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": "strong-test-password"},
    )
    assert account_login.status_code == 200

    merged = client.post(
        "/api/v1/auth/merge-anonymous",
        headers={"Authorization": f"Bearer {account_login.json()['access_token']}"},
        json=guest_credentials,
    )
    assert merged.status_code == 200
    assert merged.json()["merged_events"] == 1

    profile = client.get(
        "/api/v1/me/taste-profile",
        headers={"Authorization": f"Bearer {account_login.json()['access_token']}"},
    )
    assert profile.status_code == 200
    assert profile.json()["events_count"] >= 1
    assert profile.json()["top_artists"][0]["name"] == "guest history artist"
    with SessionLocal() as db:
        assert db.scalar(select(AnonymousDevice).where(
            AnonymousDevice.device_id == guest_credentials["device_id"]
        )) is None


def test_russian_seed_prioritizes_artist_radio_and_russian_language_candidates(monkeypatch):
    auth = client.post("/api/v1/auth/anonymous", json=_device_credentials()).json()
    user_id = auth["user_id"]
    suffix = int(uuid.uuid4().hex[:7], 16)
    seed_id = 1700000000 + suffix
    russian_id = 1800000000 + suffix
    western_id = 1900000000 + suffix
    artist_id = 2000000000 + suffix

    russian_track = {
        "id": russian_id,
        "title": "Касание",
        "isrc": f"RU-{suffix}",
        "rank": 100000,
        "artist": {"name": "Мияги"},
        "album": {"title": "Касание", "cover_xl": ""},
    }
    western_track = {
        "id": western_id,
        "title": "Something New",
        "isrc": f"EN-{suffix}",
        "rank": 900000,
        "artist": {"name": "Dua Lipa"},
        "album": {"title": "Something New", "cover_xl": ""},
    }

    with SessionLocal() as db:
        seed = CatalogTrack(
            deezer_id=seed_id,
            title="Cadillac",
            artist="MORGENSHTERN",
            album="Legendary",
            duration_sec=180,
            metadata_json=f'{{"artist":{{"id":{artist_id}}}}}',
        )
        db.add(seed)
        db.flush()
        db.add(UserEvent(
            event_key=str(uuid.uuid4()),
            user_id=user_id,
            catalog_track_id=seed.id,
            event_type="like",
            created_at=datetime.utcnow(),
        ))
        db.commit()

    monkeypatch.setattr(
        recommendation_module,
        "track_similar",
        lambda deezer_id, limit, db: {"data": [western_track], "tags": []},
    )

    def fake_deezer(path, params=None, timeout=12):
        if path == f"/artist/{artist_id}/radio":
            # Place the western track first to ensure language relevance, not
            # provider ordering, is what lifts the Russian-language candidate.
            return {"data": [western_track, russian_track]}
        return {"data": []}

    monkeypatch.setattr(recommendation_module, "_get_deezer", fake_deezer)
    response = client.get(
        "/api/v1/recommendations/feed?language=ru&limit=10",
        headers={"Authorization": f"Bearer {auth['access_token']}"},
    )

    assert response.status_code == 200
    ids = [item["id"] for item in response.json()["data"]]
    assert ids.index(russian_id) < ids.index(western_id)


def test_russian_track_radio_prioritizes_artist_radio_candidates(monkeypatch):
    auth = client.post("/api/v1/auth/anonymous", json=_device_credentials()).json()
    suffix = int(uuid.uuid4().hex[:7], 16)
    seed_id = 2100000000 + suffix
    artist_id = 2200000000 + suffix
    russian_id = 2300000000 + suffix
    western_id = 2400000000 + suffix

    russian_track = {
        "id": russian_id,
        "title": "Касание",
        "isrc": f"RU-RADIO-{suffix}",
        "artist": {"name": "Мияги"},
        "album": {"title": "Касание"},
    }
    western_track = {
        "id": western_id,
        "title": "Something New",
        "isrc": f"EN-RADIO-{suffix}",
        "artist": {"name": "Dua Lipa"},
        "album": {"title": "Something New"},
    }

    with SessionLocal() as db:
        db.add(CatalogTrack(
            deezer_id=seed_id,
            title="Cadillac",
            artist="MORGENSHTERN",
            album="Legendary",
            duration_sec=180,
            metadata_json=f'{{"artist":{{"id":{artist_id}}}}}',
        ))
        db.commit()

    monkeypatch.setattr(
        recommendation_module,
        "track_similar",
        lambda deezer_id, limit, db: {"data": [western_track], "tags": []},
    )

    def fake_deezer(path, params=None, timeout=12):
        if path == f"/artist/{artist_id}/radio":
            return {"data": [western_track, russian_track]}
        return {"data": []}

    monkeypatch.setattr(recommendation_module, "_get_deezer", fake_deezer)
    response = client.get(
        f"/api/v1/tracks/{seed_id}/radio?language=ru&limit=10",
        headers={"Authorization": f"Bearer {auth['access_token']}"},
    )
    assert response.status_code == 200
    ids = [item["id"] for item in response.json()["data"]]
    assert ids.index(russian_id) < ids.index(western_id)


def test_track_radio_excludes_recently_played_tracks(monkeypatch):
    auth = client.post("/api/v1/auth/anonymous", json=_device_credentials()).json()
    user_id = auth["user_id"]
    suffix = int(uuid.uuid4().hex[:7], 16)
    seed_id = 2500000000 + suffix
    recent_id = 2600000000 + suffix
    fresh_id = 2700000000 + suffix
    artist_id = 2800000000 + suffix

    recent_candidate = {
        "id": recent_id,
        "title": "Already Heard",
        "artist": {"name": "Related Artist"},
        "album": {"title": "Related Album"},
    }
    fresh_candidate = {
        "id": fresh_id,
        "title": "Fresh Track",
        "artist": {"name": "Another Artist"},
        "album": {"title": "Fresh Album"},
    }

    with SessionLocal() as db:
        seed = CatalogTrack(
            deezer_id=seed_id,
            title="Seed Track",
            artist="Seed Artist",
            album="Seed Album",
            duration_sec=180,
            metadata_json=f'{{"artist":{{"id":{artist_id}}}}}',
        )
        recent = CatalogTrack(
            deezer_id=recent_id,
            title="Already Heard",
            artist="Related Artist",
            album="Related Album",
            duration_sec=180,
            metadata_json="{}",
        )
        db.add_all([seed, recent])
        db.flush()
        db.add(UserEvent(
            event_key=str(uuid.uuid4()),
            user_id=user_id,
            catalog_track_id=recent.id,
            event_type="play",
            created_at=datetime.utcnow(),
        ))
        db.commit()

    monkeypatch.setattr(
        recommendation_module,
        "track_similar",
        lambda deezer_id, limit, db: {"data": [], "tags": []},
    )

    def fake_deezer(path, params=None, timeout=12):
        if path == f"/artist/{artist_id}/radio":
            return {"data": [recent_candidate, fresh_candidate]}
        return {"data": []}

    monkeypatch.setattr(recommendation_module, "_get_deezer", fake_deezer)
    response = client.get(
        f"/api/v1/tracks/{seed_id}/radio?language=ru&limit=10",
        headers={"Authorization": f"Bearer {auth['access_token']}"},
    )

    assert response.status_code == 200
    ids = [item["id"] for item in response.json()["data"]]
    assert fresh_id in ids
    assert recent_id not in ids


def test_discovery_preferences_are_created_once_and_can_be_updated():
    auth = client.post("/api/v1/auth/anonymous", json=_device_credentials()).json()
    headers = {"Authorization": f"Bearer {auth['access_token']}"}

    first = client.get("/api/v1/me/discovery-preferences", headers=headers)
    second = client.get("/api/v1/me/discovery-preferences", headers=headers)
    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json() == {"preferred_artists": [], "excluded_tags": []}
    with SessionLocal() as db:
        rows = db.scalars(
            select(UserDiscoveryPreferences).where(
                UserDiscoveryPreferences.user_id == auth["user_id"]
            )
        ).all()
        assert len(rows) == 1

    updated = client.put(
        "/api/v1/me/discovery-preferences",
        headers=headers,
        json={"preferred_artists": ["  MORGENSHTERN  "], "excluded_tags": ["remix"]},
    )
    assert updated.status_code == 200
    assert updated.json()["preferred_artists"] == ["MORGENSHTERN"]
    assert updated.json()["excluded_tags"] == ["remix"]


def test_track_radio_falls_back_to_same_artist_when_no_other_candidates_exist(monkeypatch):
    auth = client.post("/api/v1/auth/anonymous", json=_device_credentials()).json()
    suffix = int(uuid.uuid4().hex[:7], 16)
    seed_id = 3100000000 + suffix
    same_artist_id = 3200000000 + suffix

    same_artist = {
        "id": same_artist_id,
        "title": "Another Seed Artist Track",
        "artist": {"name": "Seed Artist"},
        "album": {"title": "Seed Artist Album"},
    }
    with SessionLocal() as db:
        db.add(CatalogTrack(
            deezer_id=seed_id,
            title="Seed Track",
            artist="Seed Artist",
            album="Seed Album",
            duration_sec=180,
            metadata_json="{}",
        ))
        db.commit()

    monkeypatch.setattr(
        recommendation_module,
        "track_similar",
        lambda deezer_id, limit, db: {"data": [same_artist], "tags": []},
    )
    monkeypatch.setattr(recommendation_module, "_get_deezer", lambda *args, **kwargs: {"data": []})

    response = client.get(
        f"/api/v1/tracks/{seed_id}/radio?language=ru&limit=10",
        headers={"Authorization": f"Bearer {auth['access_token']}"},
    )
    assert response.status_code == 200
    ids = [item["id"] for item in response.json()["data"]]
    assert same_artist_id in ids


def test_track_radio_uses_youtube_search_when_radio_sources_are_down(monkeypatch):
    auth = client.post("/api/v1/auth/anonymous", json=_device_credentials()).json()
    suffix = int(uuid.uuid4().hex[:7], 16)
    seed_id = 3500000000 + suffix

    def youtube_row(offset, title):
        return {
            "id": 8_100_000_000_000_000_000 + suffix * 10 + offset,
            "title": title,
            "duration": 180,
            "provider": "youtube_music",
            "videoId": "dQw4w9WgXcQ",
            "artist": {"id": None, "name": "Outage Artist"},
            "album": {"id": None, "title": ""},
        }

    with SessionLocal() as db:
        db.add(CatalogTrack(
            deezer_id=seed_id,
            title="Outage Seed",
            artist="Outage Artist",
            album="",
            duration_sec=180,
            metadata_json="{}",
        ))
        db.commit()

    def deezer_blocked(*args, **kwargs):
        raise HTTPException(503, "Deezer HTTP 403")

    monkeypatch.setattr(recommendation_module, "_get_deezer", deezer_blocked)
    monkeypatch.setattr(
        recommendation_module,
        "track_similar",
        lambda deezer_id, limit, db: {"data": [], "tags": []},
    )
    queries = []

    def fake_search(query, limit):
        queries.append(query)
        return [youtube_row(1, "Outage Seed"), youtube_row(2, "Second"), youtube_row(3, "Third")]

    monkeypatch.setattr(recommendation_module, "_youtube_search", fake_search)
    response = client.get(
        f"/api/v1/tracks/{seed_id}/radio?limit=10",
        headers={"Authorization": f"Bearer {auth['access_token']}"},
    )

    assert response.status_code == 200
    assert queries == ["Outage Artist"]
    data = response.json()["data"]
    assert [item["title"] for item in data] == ["Second", "Third"]
    assert data[0]["videoId"] == "dQw4w9WgXcQ"
