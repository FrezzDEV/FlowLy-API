import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)
endpoint = "/api/v1/stream/match"
track = dict(title="Песня", artist="Группа", duration_sec=185)


@pytest.mark.parametrize("provider,key", [
    ("bandcamp", "band/track/song"), ("soundcloud", "band/song"),
    ("vk", "-43_78"), ("yandex", "123"),
])
def test_stream_match(provider, key):
    row = dict(track, provider_id=key, title="Группа — Песня")
    response = client.post(endpoint, json=dict(track, provider=provider, candidates=[
        dict(row, duration_sec=30), dict(row, artist="Другая группа"),
        dict(row, title="Песня (remix)"), dict(row, title="Группа Песня"), dict(row, provider_id="https://example.org"),
    ]))
    assert response.json() == {"provider": provider, "ids": []}
    response = client.post(endpoint, json=dict(track, provider=provider, candidates=[row, row]))
    assert response.json() == {"provider": provider, "ids": [key]}


def test_best_duration_and_bandcamp_missing_duration():
    row = dict(track, provider_id="band/track/song")
    body = dict(track, provider="bandcamp", candidates=[
        dict(row, duration_sec=0), dict(row, provider_id="band/track/closer", duration_sec=184),
    ])
    assert client.post(endpoint, json=body).json()["ids"] == ["band/track/closer", "band/track/song"]
    body.update(provider="vk", candidates=[dict(row, provider_id="1_2", duration_sec=0)])
    assert client.post(endpoint, json=body).json()["ids"] == []


def test_no_credentials_and_bounded_batch():
    row = dict(track, provider_id="123")
    for rows in [[dict(row, token="private")], [row] * 21]:
        response = client.post(endpoint, json=dict(track, provider="yandex", candidates=rows))
        assert response.status_code == 422
