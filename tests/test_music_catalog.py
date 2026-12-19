from fastapi.testclient import TestClient

from app.main import app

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


def test_recommendation_locks_are_scoped_per_track():
    from app.music_catalog import _similar_cache_lock

    first = _similar_cache_lock(1001)
    assert first is _similar_cache_lock(1001)
    assert first is not _similar_cache_lock(1002)


def test_stream_match_locks_are_scoped_per_track():
    from app.music_catalog import _stream_match_lock

    first = _stream_match_lock(2001)
    assert first is _stream_match_lock(2001)
    assert first is not _stream_match_lock(2002)
