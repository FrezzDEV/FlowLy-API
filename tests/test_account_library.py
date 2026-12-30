from fastapi.testclient import TestClient
from app.main import app
from app.public_playlists import publisher

client = TestClient(app)
url = "/api/v1/me/library/sync"


def test_repeat_order_and_history_clear_across_devices(monkeypatch):
    from uuid import uuid4

    uid = uuid4().hex
    monkeypatch.setitem(app.dependency_overrides, publisher, lambda: uid)
    epoch = "X-FlowLy-Recent-Epoch"

    def plays(keys):
        return {"recent": {k: {"title": k, "artist": "Demo"} for k in keys}}

    first = client.post(url, json=plays("AB"))
    assert first.headers[epoch] == "0"
    client.post(url, json=plays("BA"))
    assert list(client.post(url, json={}).json()["recent"]) == ["B", "A"]
    cleared = client.post(url, json={**plays("BA"), "clear_recent": True})
    assert cleared.json()["recent"] == {}
    assert cleared.headers[epoch] == "1"
    stale = client.post(url, json=plays("CBA"), headers={epoch: "0"})
    assert stale.status_code == 409 and stale.headers[epoch] == "1"
    assert client.post(url, json={}).json()["recent"] == {}
    result = client.post(url, json=plays("C"), headers={epoch: "1"})
    assert list(result.json()["recent"]) == ["C"]
    legacy = client.post(url, json=plays("DCBA"))
    assert list(legacy.json()["recent"]) == ["D", "C"]
    # A deliberate replay of a cleared track must still work.
    assert list(client.post(url, json=plays("A"), headers={epoch: "1"}).json()["recent"]) == ["A", "D", "C"]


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


def test_account_controls_are_scoped_to_the_signed_in_user():
    from time import time
    from unittest.mock import patch
    import base64
    import json
    import zlib

    endpoint = "/api/v1/me/library/account-data"
    mine = "/api/v1/public-playlists/mine"
    headers = {"Authorization": "Bearer test"}
    assert client.delete(endpoint).status_code == 401
    song = {"title": "Test", "artist": "A"}
    snapshot = [1, "List", [["Test", "A", 10, 1, None, None]]]
    payload = base64.urlsafe_b64encode(zlib.compress(json.dumps(snapshot).encode())).decode().rstrip("=")
    with patch("app.public_playlists.id_token.verify_firebase_token") as verify:
        claims = {"iss": "https://securetoken.google.com/flowly-751a7", "firebase": {"sign_in_provider": "password"},
                  "auth_time": int(time()) - 900, "name": "Artist"}
        verify.return_value = claims
        for uid in ["account-a", "account-b"]:
            claims["sub"] = uid
            assert client.post(url, headers=headers, json={"recent": {"a": song}, "artists": ["A"]}).is_success
            assert client.put(mine + "/test", headers=headers, json={"payload": payload, "show_author": True}).is_success
        data = client.post(url, headers=headers, json={"clear_recent": True}).json()
        assert data["recent"] == {} and data["artists"] == ["A"]
        assert client.delete(endpoint, headers=headers).status_code == 403
        claims["auth_time"] = int(time())
        assert client.delete(endpoint, headers=headers).status_code == 204
        assert client.post(url, headers=headers, json={}).json()["artists"] == []
        assert client.get(mine + "/list", headers=headers).json() == []
        claims["sub"] = "account-a"
        assert client.post(url, headers=headers, json={}).json()["recent"]["a"]["title"] == "Test"
        assert client.get(mine + "/list", headers=headers).json()[0]["author"] == "Artist"
        assert client.delete(endpoint, headers=headers).status_code == 204
