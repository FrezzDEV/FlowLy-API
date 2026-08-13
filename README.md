# FlowLy API

Private backend for FlowLy. The mobile app must never store production secrets or connect directly to the database.

## Stack
- FastAPI
- SQLAlchemy
- PostgreSQL in production (SQLite supported for local development)
- JWT authentication
- Argon2 password hashing

## Implemented domains
- authentication and profile data
- avatar URL / language / download directory
- server-side content filters
- original-first and duplicate suppression rules
- remix / cover / parody filtering
- AI-generated content filtering
- studio / live / acoustic / clean controls
- recommendations
- related tracks
- favorites
- listening history
- followers / following
- profile statistics
- comments
- lyrics metadata
- application update metadata
- download endpoint (intentionally disabled until storage is ready)

## Content filtering
`UserFilterSettings` is stored per user and applied by `/api/v1/recommendations` and `/api/v1/tracks/{track_id}/related`.

Track versions are represented by `TrackMetadata.version_type`:
`original`, `remix`, `cover`, `parody`, `live`, `acoustic`, `clean`.

`TrackMetadata.is_ai_generated` and `canonical_id` provide AI and duplicate controls.

## Important API routes

### Profile
- `GET /api/v1/me`
- `PATCH /api/v1/me`
- `GET /api/v1/me/stats`
- `GET /api/v1/me/history`
- `GET /api/v1/me/favorites`

### Filters
- `GET /api/v1/me/filters`
- `PUT /api/v1/me/filters`

### Music
- `GET /api/v1/tracks`
- `GET /api/v1/recommendations`
- `GET /api/v1/tracks/{track_id}/related`
- `POST /api/v1/tracks/{track_id}/favorite`
- `POST /api/v1/history/{track_id}`
- `GET /api/v1/tracks/{track_id}/comments`
- `POST /api/v1/tracks/{track_id}/comments`
- `GET /api/v1/tracks/{track_id}/lyrics`
- `PUT /api/v1/tracks/{track_id}/lyrics`

### Social
- `POST /api/v1/users/{user_id}/follow`

### Updates
- `GET /api/v1/updates/latest`

### Downloads
- `GET /api/v1/tracks/{track_id}/download`

Downloads are intentionally **disabled** until FlowLy storage is ready. The endpoint returns HTTP `503` rather than redirecting users to an external website.

## Run locally

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload
```

API docs: `/docs`

## Environment

See `.env.example`. Never commit production secrets, database passwords, JWT keys, or tokens.

## Testing

```bash
pip install -r requirements.txt pytest
pytest -q
```
