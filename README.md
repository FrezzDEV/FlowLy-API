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
- `GET /api/v1/chart`
- `GET /api/v1/track/{deezer_id}`
- `GET /api/v1/track/{deezer_id}/stream` (returns `yt_video_id` only)
- `POST /api/v1/stream/match` (rank on-device search results for SoundCloud, Bandcamp, VK or Yandex Music)
- `GET /api/v1/track/{deezer_id}/lyrics`
- `GET /api/v1/track/{deezer_id}/similar`

The API never fetches, stores, proxies, or returns audio bytes or stream URLs. The Android client resolves `yt_video_id` locally with NewPipe Extractor.

For `POST /api/v1/stream/match`, send `provider` (`soundcloud`, `bandcamp`, `vk` or `yandex`), `title`, `artist`, `duration_sec` and up to 20 `candidates` with the same recording fields plus `provider_id`. The response contains `provider` and up to three ranked `ids`. Bandcamp can report zero seconds during search. The device checks duration before starting playback. Keep tokens and media URLs on the device.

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

## Anonymous profiles and personalized recommendations

Registration is optional. On first launch the Android client generates a UUID device ID and a cryptographically random device secret, then calls `POST /api/v1/auth/anonymous`. The API creates one anonymous user profile per device and returns a bearer token. Repeating the request with the same device credentials returns the existing profile; an incorrect secret is rejected.

A guest can convert the same profile to a registered account with `POST /api/v1/auth/upgrade`. The user ID and associated listening events remain unchanged, so history and recommendation signals are preserved.

### Recommendation API

- `POST /api/v1/auth/anonymous` — create or restore an anonymous device profile.
- `POST /api/v1/auth/upgrade` — add email, username and password to a guest profile while preserving its user ID.
- `POST /api/v1/auth/merge-anonymous` — transfer a second device's anonymous listening events into an existing signed-in account.
- `POST /api/v1/events/batch` — idempotent batch ingestion of play, complete, skip, like, unlike, repeat, playlist_add and dislike events.
- `GET /api/v1/me/taste-profile` — calculated artist and genre preference weights.
- `GET /api/v1/recommendations/feed?language=ru` — personalized feed with pagination and language-aware ranking (`ru`, `uk`, `en`).
- `GET /api/v1/recommendations/discover?language=ru` — discovery feed using the same regional preference.
- `GET /api/v1/recommendations/discover` — discovery feed that favours unfamiliar artists.
- `GET /api/v1/tracks/{deezer_id}/radio` — similar-track radio for a seed track.

Events are associated with the cached Deezer catalog identity, not a provider-specific stream URL. The API never proxies audio. Event batches are deduplicated by client-generated UUID event IDs. Artist and genre signals use positive and negative feedback with 30-day half-life decay. Candidate retrieval uses Last.fm similar tracks where configured and falls back to Deezer radio/chart data.

The initial recommendation engine is deterministic and rule-based; it does not claim to train a machine-learning model. New tables (`anonymous_devices`, `user_events`, `user_taste_profiles`) are created by SQLAlchemy metadata initialization on startup. Existing user, history, favorite and filter tables are preserved.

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

### Playback diagnostics

`POST /api/v1/playback/errors` accepts a bounded client report and returns 204. Search Render runtime logs for `playback_error`. The JSON includes the device timestamp in UTC, app version, title, artist, provider, stage and reason. Optional fields include `http_status`, `player_code`, `exo_code` and `exo_name`. A missing HTTP status means the client had no confirmed status. Failed attempts may precede successful fallback playback.

These are unverified client reports. The public endpoint has a separate limit of 20 requests per minute per IP per process. It does not store events in the database. Keep credentials, URLs, exception messages and user or device identifiers out of the request.

The client sends `stage=download` for failed audio transfers and `reason=invalid_audio` when the response fails the container or media type check. A subsequent attempt can still succeed.
