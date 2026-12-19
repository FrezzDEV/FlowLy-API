from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_health():
    response = client.get('/health')
    assert response.status_code == 200
    assert response.json()['service'] == 'flowly-api'
    assert response.json()['database'] == 'ok'
    assert response.json()['deezer_id_type'] == 'bigint'


def test_registration_login_and_filters():
    email = 'test-flowly@example.com'
    username = 'flowly_test_user'
    password = 'test-password-123'

    response = client.post('/api/v1/auth/register', json={
        'email': email,
        'username': username,
        'password': password,
    })
    assert response.status_code in (201, 409)

    token_response = client.post('/api/v1/auth/login', data={
        'username': email,
        'password': password,
    })
    assert token_response.status_code == 200
    token = token_response.json()['access_token']
    headers = {'Authorization': f'Bearer {token}'}

    filters = client.get('/api/v1/me/filters', headers=headers)
    assert filters.status_code == 200

    updated = client.put('/api/v1/me/filters', headers=headers, json={
        'hide_remixes': True,
        'hide_covers': True,
        'hide_parodies': True,
        'hide_ai': True,
        'originals_first': True,
        'hide_duplicates': True,
        'allow_studio': True,
        'allow_live': False,
        'allow_acoustic': False,
        'allow_clean': True,
    })
    assert updated.status_code == 200
    assert updated.json()['hide_ai'] is True


def test_rate_limit_uses_forwarded_client_ip(monkeypatch):
    from app import main as app_main

    app_main._rate_buckets.clear()
    monkeypatch.setattr(app_main, "_RATE_LIMIT", 1)

    first_client = client.get(
        "/api/v1/search",
        headers={"x-forwarded-for": "198.51.100.10"},
    )
    repeated_client = client.get(
        "/api/v1/search",
        headers={"x-forwarded-for": "198.51.100.10"},
    )
    second_client = client.get(
        "/api/v1/search",
        headers={"x-forwarded-for": "198.51.100.11"},
    )

    assert first_client.status_code == 200
    assert repeated_client.status_code == 429
    assert second_client.status_code == 200
    app_main._rate_buckets.clear()
