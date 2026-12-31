import uuid

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)
TRACK = {"title": "Song", "artist": "Singer", "duration": 200}


def _auth():
    response = client.post("/api/v1/auth/anonymous", json={"device_id": str(uuid.uuid4()), "device_secret": uuid.uuid4().hex * 2})
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_a_room_is_created_joined_and_followed():
    host, guest, stranger = _auth(), _auth(), _auth()
    created = client.post("/api/v1/rooms", json={"name": "Host"}, headers=host)
    assert created.status_code == 201
    code = created.json()["code"]
    assert created.json()["is_host"] is True

    assert client.get(f"/api/v1/rooms/{code}", headers=stranger).status_code == 403
    joined = client.post(f"/api/v1/rooms/{code.lower()}/join", json={"name": "Guest"}, headers=guest)
    assert [member["name"] for member in joined.json()["members"]] == ["Host", "Guest"]

    assert client.put(f"/api/v1/rooms/{code}/state", json={"track": TRACK}, headers=guest).status_code == 403
    assert client.post(f"/api/v1/rooms/{code}/requests", json={"track": TRACK}, headers=guest).status_code == 201
    state = {"track": TRACK, "upcoming": [TRACK], "position_ms": 5000, "playing": True}
    published = client.put(f"/api/v1/rooms/{code}/state", json=state, headers=host).json()
    request = published["requests"][0]
    assert request["by"] == "Guest" and request["track"]["title"] == "Song"

    seen = client.get(f"/api/v1/rooms/{code}", headers=guest).json()
    assert seen["track"]["title"] == "Song" and seen["position_ms"] == 5000 and seen["playing"]
    assert seen["requests"] == []

    emptied = client.put(f"/api/v1/rooms/{code}/state", json={**state, "accepted": [request["id"]]}, headers=host)
    assert emptied.json()["requests"] == []
    assert client.post(f"/api/v1/rooms/{code}/leave", headers=host).status_code == 200
    assert client.get(f"/api/v1/rooms/{code}", headers=guest).status_code == 404


def test_bad_tracks_are_refused():
    host = _auth()
    code = client.post("/api/v1/rooms", json={"name": "Host"}, headers=host).json()["code"]
    for track in ({"title": "x"}, {"title": "x" * 5000, "artist": "y"}):
        assert client.post(f"/api/v1/rooms/{code}/requests", json={"track": track}, headers=host).status_code == 422


def test_ai_flags_are_empty_for_unknown_tracks():
    assert client.get("/api/v1/tracks/ai-flags?ids=1,abc,2").json() == {"ids": []}


def test_room_avatars_are_scoped_and_refresh_on_rejoin():
    host, guest = _auth(), _auth()
    photo = "https://lh3.googleusercontent.com/a/example=s96-c"
    created = client.post("/api/v1/rooms", json={"name": "Host", "avatar": photo}, headers=host).json()
    url = "/api/v1/rooms/" + created["code"]
    joined = client.post(url + "/join", json={"name": "Guest", "avatar": photo + "2"}, headers=guest).json()
    assert [m["self"] for m in joined["members"]] == [False, True]
    assert joined["members"][0]["avatar"] == photo
    assert client.get(url, headers=host).json()["members"][1]["avatar"] == photo + "2"
    client.post(url + "/join", json={"name": "Guest", "avatar": "https://lh3.googleusercontent.com.example.org/x"}, headers=guest)
    assert client.get(url, headers=host).json()["members"][1]["avatar"] is None
