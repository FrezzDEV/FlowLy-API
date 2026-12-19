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
    assert "/api/v1/chart/popular" in paths
    assert "/api/v1/plays/{deezer_id}" in paths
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



def test_global_popularity_counts_recorded_plays():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.db import Base, get_db
    from app.music_models import CatalogPlayEvent, CatalogTrack

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)

    def override_get_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        with session_factory() as db:
            db.add(CatalogTrack(
                id=9001,
                deezer_id=2_693_784_702,
                title="FlowLy Test Track",
                artist="FlowLy Artist",
                album="Test Album",
                duration_sec=180,
                metadata_json='{"artist": {}, "album": {}}',
            ))
            db.commit()

        for _ in range(3):
            response = client.post("/api/v1/plays/2693784702")
            assert response.status_code == 202

        response = client.get("/api/v1/chart/popular?days=30")
        assert response.status_code == 200
        payload = response.json()
        assert payload["data"][0]["id"] == 2_693_784_702
        assert payload["data"][0]["play_count"] == 3
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()
