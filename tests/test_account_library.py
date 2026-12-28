from fastapi.testclient import TestClient
from app.main import app
from app.public_playlists import publisher

client = TestClient(app)
url = "/api/v1/me/library/sync"


def test_library():
    assert client.post(url, json={}).status_code == 401
    app.dependency_overrides[publisher] = lambda: "one"
    try:
        song = {"title": "Track", "artist": "A", "duration": 10, "album": "Album"}
        data = {"favorites": {"d1": song}, "artists": ["A"], "recent": {"d1": song}}
        assert client.post(url, json=data).json() == data
        assert client.post(url, json={"artists": ["B"]}).json()["artists"] == ["A", "B"]
        assert client.post(url, json={"favorites": {"d1": {**song, "localAudioPath": "/x"}}}).status_code == 422
        app.dependency_overrides[publisher] = lambda: "two"
        assert client.post(url, json={}).json() == {"favorites": {}, "recent": {}, "artists": []}
        app.dependency_overrides[publisher] = lambda: "one"
        result = client.post(url, json={"removed": ["d1"], "unfollowed": ["a"]}).json()
        assert result == {"favorites": {}, "artists": ["B"], "recent": {"d1": song}}
        assert client.post(url, json={}).json() == result
    finally:
        app.dependency_overrides.clear()
