from fastapi.testclient import TestClient

from app.main import app
from app.db import SessionLocal

client = TestClient(app)


def test_catalog_search_empty_query_is_safe():
    response = client.get("/api/v1/search")
    assert response.status_code == 200
    assert response.json() == {"data": []}


def test_catalog_search_accepts_pagination_offset(monkeypatch):
    from app import music_catalog

    seen = {}
    def fake_deezer(path, params=None):
        seen.update(params or {})
        return {"data": []}

    monkeypatch.setattr(music_catalog, "_get_deezer", fake_deezer)
    response = client.get("/api/v1/search?q=flowly&limit=25&index=50")
    assert response.status_code == 200
    assert seen["index"] == 50


def test_music_routes_are_registered():
    paths = set(app.openapi()['paths'])
    assert "/api/v1/chart" in paths
    assert "/api/v1/track/{deezer_id}/stream" in paths
    assert "/api/v1/track/{deezer_id}/lyrics" in paths
    assert "/api/v1/track/{deezer_id}/similar" in paths


def test_stream_id_validator_rejects_non_video_ids():
    from app.music_catalog import YT_ID
    assert YT_ID.fullmatch("dQw4w9WgXcQ")
    assert not YT_ID.fullmatch("not-a-video-id")


def test_catalog_deezer_id_uses_bigint():
    from sqlalchemy import BigInteger
    from app.music_models import CatalogTrack

    column = CatalogTrack.__table__.c.deezer_id
    assert isinstance(column.type, BigInteger)


def test_track_route_accepts_deezer_ids_above_int32(monkeypatch):
    from app.music_models import CatalogTrack

    deezer_id = 2_693_784_702
    track = CatalogTrack(
        id=1,
        deezer_id=deezer_id,
        title="Large ID test",
        artist="FlowLy",
        album="Test",
        duration_sec=180,
        metadata_json='{"artist": {}, "album": {}}',
    )
    monkeypatch.setattr("app.music_catalog._get_track", lambda requested_id, db: track)

    response = client.get(f"/api/v1/track/{deezer_id}")
    assert response.status_code == 200
    assert response.json()["id"] == deezer_id


def test_cached_recommendation_track_can_resolve_stream_without_deezer(monkeypatch):
    from app import music_catalog
    from app.music_models import CatalogTrack
    from sqlalchemy import select

    deezer_id = 2_600_000_000
    raw = {
        "id": deezer_id,
        "title": "Cached Radio Track",
        "isrc": "TEST-CACHE-STREAM",
        "duration": 184,
        "artist": {"id": 42, "name": "FlowLy Test Artist"},
        "album": {"title": "FlowLy Test Album", "cover_xl": ""},
    }
    with SessionLocal() as db:
        cached = music_catalog._cache_tracks([raw], db)
        assert len(cached) == 1
        assert db.scalar(
            select(CatalogTrack).where(CatalogTrack.deezer_id == deezer_id)
        ) is not None

    monkeypatch.setattr(
        music_catalog,
        "_match_youtube_music",
        lambda track: "dQw4w9WgXcQ",
    )
    monkeypatch.setattr(
        music_catalog,
        "_get_deezer",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("unexpected Deezer lookup")),
    )
    response = client.get(f"/api/v1/track/{deezer_id}/stream")
    assert response.status_code == 200
    assert response.json()["yt_video_id"] == "dQw4w9WgXcQ"



def test_deezer_get_requests_are_cached_briefly(monkeypatch):
    import httpx
    from app import music_catalog

    music_catalog._DEEZER_RESPONSE_CACHE.clear()
    monkeypatch.setattr(music_catalog, "_DEEZER_LAST_REQUEST_AT", 0.0)
    monkeypatch.setattr(music_catalog, "sleep", lambda seconds: None)
    calls = []

    def fake_get(url, params=None, timeout=12, headers=None):
        calls.append((url, params))
        request = httpx.Request("GET", url)
        return httpx.Response(200, json={"data": [{"id": 123}]}, request=request)

    monkeypatch.setattr(music_catalog.httpx, "get", fake_get)
    first = music_catalog._get_deezer("/test/cache", {"q": "flowly-cache-test"})
    second = music_catalog._get_deezer("/test/cache", {"q": "flowly-cache-test"})

    assert first == second == {"data": [{"id": 123}]}
    assert len(calls) == 1
    music_catalog._DEEZER_RESPONSE_CACHE.clear()


def test_deezer_forbidden_is_reported_as_upstream_unavailable(monkeypatch):
    import httpx
    from fastapi import HTTPException
    from app import music_catalog

    music_catalog._DEEZER_RESPONSE_CACHE.clear()
    monkeypatch.setattr(music_catalog, "_DEEZER_LAST_REQUEST_AT", 0.0)
    monkeypatch.setattr(music_catalog, "sleep", lambda seconds: None)

    def fake_get(url, params=None, timeout=12, headers=None):
        request = httpx.Request("GET", url)
        return httpx.Response(403, text="forbidden", request=request)

    monkeypatch.setattr(music_catalog.httpx, "get", fake_get)
    try:
        music_catalog._get_deezer("/test/forbidden")
        assert False, "Expected Deezer 403 to be surfaced"
    except HTTPException as exc:
        assert exc.status_code == 503
        assert "HTTP 403" in exc.detail



def test_youtube_candidate_becomes_standalone_catalog_track():
    from app.music_catalog import _youtube_candidate_to_raw, YT_ID

    raw = _youtube_candidate_to_raw({
        "videoId": "dQw4w9WgXcQ",
        "title": "Never Gonna Give You Up",
        "artists": [{"name": "Rick Astley"}],
        "album": {"name": "Whenever You Need Somebody"},
        "duration": "3:33",
        "thumbnails": [{"url": "https://example.com/cover.jpg"}],
    })
    assert raw is not None
    assert raw["provider"] == "youtube_music"
    assert raw["videoId"] == "dQw4w9WgXcQ"
    assert raw["id"] > 7_000_000_000_000_000_000
    assert YT_ID.fullmatch(raw["videoId"])


def test_youtube_radio_candidate_fields_are_accepted():
    from app.music_catalog import _youtube_candidate_to_raw

    raw = _youtube_candidate_to_raw({
        "videoId": "dQw4w9WgXcQ",
        "title": "Radio Track",
        "artists": [{"name": "Radio Artist"}],
        "length": "3:33",
        "thumbnail": [{"url": "https://example.com/radio.jpg"}],
    })
    assert raw is not None
    assert raw["duration"] == 213
    assert raw["album"]["cover_xl"] == "https://example.com/radio.jpg"


def test_default_search_falls_back_to_youtube_without_deezer(monkeypatch):
    from fastapi import HTTPException
    from app import music_catalog

    monkeypatch.setattr(
        music_catalog, "_get_deezer",
        lambda *args, **kwargs: (_ for _ in ()).throw(HTTPException(503, "Deezer blocked")),
    )
    monkeypatch.setattr(music_catalog, "_youtube_search", lambda query, limit: [{
        "id": 8_123_456_789_012_345_678,
        "title": "Fallback Track",
        "title_short": "Fallback Track",
        "isrc": None,
        "duration": 180,
        "link": "",
        "preview": "",
        "provider": "youtube_music",
        "videoId": "dQw4w9WgXcQ",
        "artist": {"id": None, "name": "Fallback Artist", "picture_xl": "", "picture_big": ""},
        "album": {"id": None, "title": "Fallback Album", "cover_xl": "", "cover_big": ""},
    }])
    response = client.get("/api/v1/search?q=fallback-regression")
    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload
    assert payload[0]["title"] == "Fallback Track"
    assert payload[0]["search_source"] == "youtube_music"


def test_public_track_preserves_youtube_provider_identity():
    from app import music_catalog
    from app.music_models import CatalogTrack
    from sqlalchemy import select

    deezer_id = 8_123_456_789_012_345_678
    raw = {
        "id": deezer_id,
        "title": "YouTube Catalog Identity",
        "duration": 180,
        "provider": "youtube_music",
        "videoId": "dQw4w9WgXcQ",
        "artist": {"name": "FlowLy Artist"},
        "album": {"title": "FlowLy Album"},
    }
    with SessionLocal() as db:
        rows = music_catalog._cache_tracks([raw], db)
        assert len(rows) == 1
        public = music_catalog._public_track(rows[0])
        assert public["provider"] == "youtube_music"
        assert public["videoId"] == "dQw4w9WgXcQ"


def test_track_similar_falls_back_to_youtube_music_when_deezer_radio_fails(monkeypatch):
    from fastapi import HTTPException
    from app import music_catalog

    deezer_id = 2_612_345_678
    raw = {
        "id": deezer_id,
        "title": "Radio Fallback Seed",
        "duration": 180,
        "artist": {"name": "FlowLy Test Artist"},
        "album": {"title": "FlowLy Test Album"},
    }
    with SessionLocal() as db:
        rows = music_catalog._cache_tracks([raw], db)
        assert rows
    monkeypatch.setattr(music_catalog.settings, "lastfm_api_key", "")
    monkeypatch.setattr(
        music_catalog, "_get_deezer",
        lambda *args, **kwargs: (_ for _ in ()).throw(HTTPException(503, "Deezer blocked")),
    )
    monkeypatch.setattr(
        music_catalog, "_youtube_radio_tracks",
        lambda track, limit, db: [{
            "id": 8_123_456_789_012_345_678,
            "title": "Related YouTube Track",
            "artist": {"name": "Related Artist"},
            "album": {"title": "Related Album"},
        }],
    )
    response = client.get(f"/api/v1/track/{deezer_id}/similar?limit=10")
    assert response.status_code == 200
    payload = response.json()["data"]
    assert len(payload) == 1
    assert payload[0]["title"] == "Related YouTube Track"


def test_youtube_search_retries_general_results_when_song_filter_has_no_usable_rows(monkeypatch):
    import sys
    from types import SimpleNamespace
    from app import music_catalog

    calls = []

    class FakeYTMusic:
        def __init__(self, **kwargs):
            pass

        def search(self, query, filter=None, limit=25):
            calls.append(filter)
            if filter == "songs":
                return [{"videoId": "dQw4w9WgXcQ", "title": "Missing Duration",
                         "artists": [{"name": "FlowLy"}]}]
            return [{"videoId": "dQw4w9WgXcQ", "title": "Recovered Track",
                     "artists": [{"name": "FlowLy"}], "duration": "3:33"}]

    monkeypatch.setitem(sys.modules, "ytmusicapi", SimpleNamespace(YTMusic=FakeYTMusic))
    rows = music_catalog._youtube_search("FlowLy", 10)
    assert calls == ["songs", None]
    assert len(rows) == 1
    assert rows[0]["title"] == "Recovered Track"
