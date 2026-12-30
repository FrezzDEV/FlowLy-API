"""Offline contracts for event ingestion, search, feed and radio."""
import json
import uuid
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from app import music_catalog as catalog, recommendations as rec
from app.db import Base
from app.main import recommendations
from app.models import Track, TrackMetadata, User, UserEvent, UserFilterSettings
from app.music_models import CatalogTrack, TrackAiReport


def song(key, artist=None):
    return {"id": key, "title": f"Example {key}", "artist": {"name": artist or f"Creator {key}"},
            "genre": "Pop", "rank": 123, "duration": 120}


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(catalog.settings, "lastfm_api_key", "")
    monkeypatch.setattr(catalog, "_youtube_radio_tracks", lambda *args: [])
    monkeypatch.setattr(catalog, "_get_deezer", Mock(side_effect=AssertionError("Unexpected catalog lookup")))
    monkeypatch.setattr(rec, "_get_deezer", lambda *args: {"data": []})
    with Session(engine, autoflush=False) as session:
        session.add(User(id=1, username="demo", email="demo@example.invalid", password_hash="unused"))
        session.commit()
        yield session
    engine.dispose()


def batch(db, *types):
    events = [rec.EventIn(event_id=str(uuid.UUID(int=i)), deezer_id=42, event_type=kind)
              for i, kind in enumerate(types, 1)]
    return rec.ingest_events(rec.EventBatchIn(events=events), db.get(User, 1), db)


def ids(result):
    return [item["id"] for item in result["data"]]


def test_rejected_batch_and_retry(db, monkeypatch):
    with pytest.raises(HTTPException, match="Unsupported event_type"):
        batch(db, "play", "invalid")
    catalog._get_deezer.assert_not_called()
    catalog._cache_track(song(42), db)
    with monkeypatch.context() as m:
        m.setattr(rec, "_taste", Mock(side_effect=RuntimeError("profile failed")))
        with pytest.raises(RuntimeError):
            batch(db, "play")
        db.rollback()
    assert db.scalar(select(UserEvent.id)) is None
    item = rec.EventIn(event_id=str(uuid.uuid4()), deezer_id=42, event_type="play")
    data = rec.EventBatchIn(events=[item, item])
    for expected in [(1, 1), (0, 2)]:
        result = rec.ingest_events(data, db.get(User, 1), db)
        assert (result["accepted"], result["duplicates"]) == expected
    assert len(db.scalars(select(UserEvent)).all()) == 1


def test_dislikes_and_confirmed_ai_apply_to_feed_discover_and_radio(db, monkeypatch):
    synthetic_id = 8_000_000_000_123_456_789
    seed, reported, rejected = catalog._cache_tracks([song(1), song(synthetic_id), song(42)], db)
    db.add(TrackAiReport(user_id=1, catalog_track_id=reported.id, reason="suspected_ai", status="confirmed"))
    db.add(UserFilterSettings(user_id=1, hide_ai=True))
    db.commit()
    batch(db, "like", "unlike", "dislike")
    assert rec.ai_flags(str(synthetic_id), db)["ids"] == [synthetic_id]
    rows = [song(synthetic_id), song(42), song(43)]
    monkeypatch.setattr(rec, "_get_deezer", lambda *args: {"data": rows})
    monkeypatch.setattr(rec, "track_similar", lambda *args: {"data": rows})
    user = db.get(User, 1)
    assert ids(rec.recommendation_feed(10, 0, "ru", user, db)) == [43]
    assert ids(rec.recommendation_discover(10, "ru", user, db)) == [43]
    assert ids(rec.track_radio(1, 10, "ru", user, db)) == [43]


def test_fixed_feed_window_and_discover_backfill(db, monkeypatch):
    user = db.get(User, 1)
    rows = [song(i, "Known") for i in range(1, 101)]
    for item in rows[-10:]:
        item["title"] = "Песня"
    monkeypatch.setattr(rec, "_get_deezer", lambda path, params: {"data": rows[:params["limit"]]})
    pages = [rec.recommendation_feed(30, offset, "ru", user, db) for offset in (0, 30)]
    assert len(set(ids(pages[0]) + ids(pages[1]))) == 60
    monkeypatch.setattr(rec, "_taste", lambda *a: ({"known": 2}, {}, []))
    rows[0] = song(999, "Fresh")
    discover = rec.recommendation_discover(10, "ru", user, db)
    assert not discover["personalized"]
    assert len(ids(discover)) == 10 and ids(discover)[0] == 999


def test_radio_refills_short_cache_and_preserves_ranking_metadata(db, monkeypatch):
    catalog._cache_track(song(1), db)
    provider = Mock(side_effect=lambda path, params: {"data": [song(i + 2) for i in range(params["limit"])]})
    monkeypatch.setattr(catalog, "_get_deezer", provider)
    for limit in (5, 30, 10):
        assert len(ids(catalog.track_similar(1, limit, db))) == limit
    assert provider.call_count == 2
    catalog._cache_track({"id": 2, "artist": {"name": "Updated"}, "title": "Updated"}, db)
    raw = json.loads(catalog._get_track(2, db).metadata_json)
    assert (raw["genre"], raw["rank"]) == ("Pop", 123)


def test_cursor_survives_provider_outage_and_recovery(db, monkeypatch):
    def deezer(path, params):
        return {"data": [song(i + params["index"] + 1) for i in range(params["limit"])]}

    def youtube(query, limit):
        return [song(i + 100) for i in range(limit)]

    offline = Mock(side_effect=HTTPException(503, "offline"))
    seen = set()
    cursor = None
    for d, y in [(deezer, youtube), (offline, youtube), (deezer, offline), (deezer, youtube)]:
        monkeypatch.setattr(catalog, "_get_deezer", d)
        monkeypatch.setattr(catalog, "_youtube_search", y)
        page = catalog.search_tracks("demo", 5, 0, "all", db, cursor=cursor)
        assert len(ids(page)) == 5 and not seen.intersection(ids(page))
        seen.update(ids(page))
        cursor = page["next_cursor"]
        assert cursor and page["has_more"]


def test_page_cache_batches_sql_and_skips_unchanged_writes(db, monkeypatch):
    statements, commits = [], []
    event.listen(db.get_bind(), "before_cursor_execute", lambda *args: statements.append(args[2]))
    event.listen(db, "after_commit", lambda *args: commits.append(1))
    monkeypatch.setattr(catalog, "_get_deezer", lambda *args: {"data": [song(i) for i in range(1, 26)]})
    first = catalog.search_tracks("demo", 25, 0, "deezer", db)
    assert len(statements) <= 6 and len(commits) == 1
    statements.clear()
    assert first == catalog.search_tracks("demo", 25, 0, "deezer", db)
    assert len(statements) == 1 and len(commits) == 1


def test_stream_refresh_rejects_other_scripts_and_live_versions(db, monkeypatch):
    track = catalog._cache_track(dict(song(3, "東空"), title="架空曲"), db)
    track.yt_video_id = "fixture0000"
    db.commit()
    fake = Mock()
    fake.return_value.search.return_value = [
        dict(title="가상곡", artists=[{"name": "푸른별"}], duration_seconds=120, videoId="fixture0001"),
        dict(title="架空曲 (Live)", artists=[{"name": "東空"}], duration_seconds=120, videoId="fixture0002"),
    ]
    monkeypatch.setattr("ytmusicapi.YTMusic", fake)
    with pytest.raises(HTTPException) as rejected:
        catalog.track_stream_id(3, refresh=True, db=db)
    assert rejected.value.status_code == 404
    db.rollback()
    assert catalog._get_track(3, db).yt_video_id == "fixture0000"


@pytest.mark.parametrize("deduplicate", [True, False])
def test_original_precedes_newer_remix(db, deduplicate):
    db.add_all([Track(id=key, title=f"Track {key}", artist="Demo") for key in (1, 2)])
    db.flush()
    db.add_all([TrackMetadata(track_id=i, canonical_id="pair", version_type=version)
                for i, version in ((1, "original"), (2, "remix"))])
    db.add(UserFilterSettings(user_id=1, originals_first=True, hide_duplicates=deduplicate, hide_remixes=False))
    db.commit()
    assert [item.id for item in recommendations(db.get(User, 1), db)] == ([1] if deduplicate else [1, 2])
