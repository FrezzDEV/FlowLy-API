import json

from fastapi.testclient import TestClient

from app.main import app

path = "/api/v1/playback/errors"
client = TestClient(app, client=("playback-test", 50000))
event = {
    "occurred_at": "2026-12-31T04:01:12+02:00", "version": "1.0.0",
    "provider": "youtube_music", "stage": "open", "artist": "Artist", "title": "Песня",
    "player_code": 0, "reason": "http", "http_status": 403,
    "exo_code": 2004, "exo_name": "ERROR_CODE_IO_BAD_HTTP_STATUS",
}


def test_playback_error_logs_structured_fields(caplog):
    response = client.post(path, json=event)
    assert response.status_code == 204 and not response.content
    line = next(r.message for r in caplog.records if r.name == "flowly.playback")
    assert line.startswith("playback_error ")
    assert json.loads(line.split(" ", 1)[1]) == dict(event, occurred_at="2026-12-31T02:01:12+00:00")


def test_untrusted_input_never_becomes_log_text(caplog):
    for fields in [{"token": "private"}, {"http_status": 999}, {"reason": "private"},
                   {"provider": "private"}, {"exo_name": "private"}, {"title": "x" * 161}]:
        assert client.post(path, json={**event, **fields}).status_code == 422
    assert client.post(path, json=dict(event, artist="artist\nprivate",
                                       title="https://test.invalid/?token=private")).status_code == 204
    assert "private" not in caplog.text
    assert "[redacted]" in caplog.text


def test_separate_diagnostics_rate_limit():
    limited = TestClient(app, client=("playback-limit-test", 50000))
    for _ in range(20):
        assert limited.post(path, json=event).status_code == 204
    assert limited.post(path, json=event).status_code == 429
    assert limited.get(path.replace("playback/errors", "search")).status_code == 200


def test_broken_download_can_report_without_http_status(caplog):
    payload = dict(event, stage="download", reason="invalid_audio")
    for field in ("http_status", "player_code", "exo_code", "exo_name"):
        payload.pop(field)
    assert client.post(path, json=payload).status_code == 204
    assert '"stage":"download"' in caplog.text
    assert '"http_status"' not in caplog.text
