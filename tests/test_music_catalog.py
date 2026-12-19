from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_catalog_search_empty_query_is_safe():
    response = client.get("/api/v1/search")
    assert response.status_code == 200
    assert response.json() == {"data": []}


def test_music_routes_are_registered():
    paths = {route.path for route in app.routes}
    assert "/api/v1/chart" in paths
    assert "/api/v1/track/{deezer_id}/stream" in paths
    assert "/api/v1/track/{deezer_id}/lyrics" in paths
    assert "/api/v1/track/{deezer_id}/similar" in paths


def test_stream_id_validator_rejects_non_video_ids():
    from app.music_catalog import YT_ID
    assert YT_ID.fullmatch("dQw4w9WgXcQ")
    assert not YT_ID.fullmatch("not-a-video-id")
