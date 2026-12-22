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
