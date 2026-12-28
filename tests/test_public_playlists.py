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


@patch("app.public_playlists.auth.verify_id_token")
def test_publication(verify):
    assert client.put(mine, json=snapshot()).status_code == 401
    assert client.delete(mine).status_code == 401
    verify.return_value = {"uid": "one", "firebase": {"sign_in_provider": "anonymous"}}
    assert client.put(mine, headers=headers, json=snapshot()).status_code == 403
    verify.return_value = {"uid": "one", "firebase": {"sign_in_provider": "google.com"}}
    assert client.put(mine, headers=headers, json=snapshot("file:///x")).status_code == 422
    item = client.put(mine, headers=headers, json=snapshot()).json()
    assert item["title"] == "Тест" and "owner" not in item
    assert client.put(mine, headers=headers, json=snapshot()).json() == item
    assert item in client.get(url).json()
    assert client.get(url + "/mine/list", headers=headers).json() == [{**item, "local_id": "123"}]
    path = url + "/" + item["id"]
    verify.return_value["uid"] = "two"
    client.delete(mine, headers=headers)
    assert client.get(path).json()["payload"] == snapshot()["payload"]
    verify.return_value["uid"] = "one"
    assert client.delete(mine, headers=headers).status_code == 204
    assert client.get(path).status_code == 404
