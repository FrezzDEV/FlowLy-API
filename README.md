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
- YouTube Music ID matching via ytmusicapi (duration tolerance: ±5 seconds)
- Last.fm similar tracks and tags
- LRCLIB plain and synchronized lyrics cache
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

### Music catalog (public, no audio proxy)
- `GET /api/v1/search?q=...`
- `GET /api/v1/chart` (external Deezer discovery chart)
- `POST /api/v1/plays/{deezer_id}` (record an actual FlowLy playback start)
- `GET /api/v1/chart/popular?days=30` (FlowLy-wide popularity ranked by recorded app plays)
- `GET /api/v1/track/{deezer_id}`
- `GET /api/v1/track/{deezer_id}/stream` (returns `yt_video_id` only)
- `GET /api/v1/track/{deezer_id}/lyrics`
- `GET /api/v1/track/{deezer_id}/similar`

The API never fetches, stores, proxies, or returns audio bytes or stream URLs. The Android client resolves `yt_video_id` locally with NewPipe Extractor.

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

See `.env.example`. Configure `LASTFM_API_KEY` for recommendations. Deezer and LRCLIB use public endpoints. Never commit production secrets, database passwords, JWT keys, or tokens.

## Testing

```bash
pip install -r requirements.txt pytest
pytest -q
```
