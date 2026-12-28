import base64
import json
import zlib
from unittest.mock import patch
from fastapi.testclient import TestClient
from app.main import app

client = TestClient(app)
url = "/api/v1/public-playlists"
mine = url + "/mine/123"
headers = {"Authorization": "Bearer test"}


def snapshot(video=None):
    data = [1, "Тест", [["A", "B", 3, 42, video, None]]]
    return {"payload": base64.urlsafe_b64encode(zlib.compress(json.dumps(data).encode())).decode().rstrip("=")}


@patch("app.public_playlists.id_token.verify_firebase_token")
def test_publication(verify):
    assert client.put(mine, json=snapshot()).status_code == 401
    assert client.delete(mine).status_code == 401
    verify.return_value = {"iss": "https://securetoken.google.com/flowly-751a7", "sub": "one", "firebase": {"sign_in_provider": "anonymous"}}
    assert client.put(mine, headers=headers, json=snapshot()).status_code == 403
    verify.return_value = {"iss": "https://securetoken.google.com/flowly-751a7", "sub": "one", "firebase": {"sign_in_provider": "google.com"}}
    assert client.put(mine, headers=headers, json=snapshot("file:///x")).status_code == 422
    item = client.put(mine, headers=headers, json=snapshot()).json()
    assert item["title"] == "Тест" and "owner" not in item
    assert client.put(mine, headers=headers, json=snapshot()).json() == item
    assert item["author"].startswith("Слушатель ")
    verify.return_value.update(name="Автор", email="private@example.com")
    item = client.put(mine, headers=headers, json={**snapshot(), "show_author": True}).json()
    assert item["author"] == "Автор" and "private@example.com" not in str(item)
    assert item in client.get(url).json()
    assert client.get(url + "/mine/list", headers=headers).json() == [{**item, "local_id": "123"}]
    path = url + "/" + item["id"]
    verify.return_value["sub"] = "two"
    client.delete(mine, headers=headers)
    assert client.get(path).json()["payload"] == snapshot()["payload"]
    verify.return_value["sub"] = "one"
    assert client.delete(mine, headers=headers).status_code == 204
    assert client.get(path).status_code == 404


def test_malformed_firebase_token_without_cloud_credentials():
    # Use the real Google verifier with a stub certificate endpoint.
    from app import public_playlists
    from unittest.mock import Mock
    with patch.object(public_playlists, "certificates", Mock(return_value=Mock(status=200, data=b"{}"))):
        assert client.get(url + "/mine/list", headers=headers).status_code == 401
