import json
import logging
import re
import hashlib
from functools import wraps
from threading import Lock
from datetime import datetime, timedelta
from time import monotonic, sleep
from difflib import SequenceMatcher

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .config import settings
from .db import get_db
from .music_models import CatalogTrack, LyricsCache, RecommendationCache, TrackLabel

router = APIRouter(prefix="/api/v1", tags=["music catalog"])
_SIMILAR_CACHE_LOCK = Lock()
_STREAM_LOOKUP_LOCK = Lock()
_DEEZER_REQUEST_LOCK = Lock()
_DEEZER_RESPONSE_CACHE: dict[tuple, tuple[float, dict]] = {}
_DEEZER_LAST_REQUEST_AT = 0.0
_LOGGER = logging.getLogger(__name__)


def _serialize_similar_requests(handler):
    @wraps(handler)
    def wrapped(*args, **kwargs):
        # The free Render service runs one instance; serialize cache misses so
        # simultaneous requests do not fan out into duplicate Last.fm lookups.
        with _SIMILAR_CACHE_LOCK:
            return handler(*args, **kwargs)
    return wrapped


YT_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")



def _title_labels(title: str) -> list[str]:
    patterns = {
        "ai": r"\b(ai generated|made with ai|suno|udio|ai cover)\b",
        "hardstyle": r"\bhard ?style\b", "hardtekk": r"\bhard ?tekk\b",
        "slowed": r"\bslowed\b", "speed_up": r"\b(speed ?up|sped ?up)\b",
        "reverb": r"\breverb\b", "nightcore": r"\bnightcore\b",
        "phonk": r"\bphonk\b", "funk": r"\bfunk\b",
        "remix": r"\b(remix|rework|bootleg)\b",
    }
    return [label for label, pattern in patterns.items() if re.search(pattern, title.casefold())]


def _get_deezer(path: str, params: dict | None = None, timeout: float = 12) -> dict:
    """Rate-limited, short-lived cached access to Deezer's public catalog API.

    Several screens can request chart, radio, track metadata and similar data
    simultaneously. Without a shared gate, one client navigation can burst
    enough requests to trigger Deezer's upstream quota and turn every endpoint
    into a misleading local 502.
    """
    global _DEEZER_LAST_REQUEST_AT
    query = params or {}
    cache_key = (path, tuple(sorted((str(key), str(value)) for key, value in query.items())))
    now = monotonic()

    with _DEEZER_REQUEST_LOCK:
        cached = _DEEZER_RESPONSE_CACHE.get(cache_key)
        if cached and cached[0] > now:
            return json.loads(json.dumps(cached[1]))
        if cached:
            _DEEZER_RESPONSE_CACHE.pop(cache_key, None)

        last_error = None
        last_status = None
        for attempt in range(3):
            # Keep the aggregate request rate below Deezer's documented public
            # API quota even when FastAPI is serving multiple requests at once.
            wait_for_slot = 0.16 - (monotonic() - _DEEZER_LAST_REQUEST_AT)
            if wait_for_slot > 0:
                sleep(wait_for_slot)
            try:
                response = httpx.get(
                    settings.deezer_api_base_url.rstrip("/") + path,
                    params=query,
                    timeout=timeout,
                    headers={
                        "User-Agent": "FlowLy/1.0",
                        "Accept": "application/json",
                    },
                )
                _DEEZER_LAST_REQUEST_AT = monotonic()
                last_status = response.status_code

                if response.status_code == 403:
                    body = response.text[:240].replace("\\n", " ")
                    _LOGGER.error("Deezer access denied: status=403 path=%s body=%s", path, body)
                    raise HTTPException(503, "Deezer is refusing requests from the API server (HTTP 403)")
                if response.status_code == 429:
                    retry_after = response.headers.get("Retry-After")
                    try:
                        delay = min(5.0, max(1.0, float(retry_after))) if retry_after else 1.0 + attempt
                    except ValueError:
                        delay = 1.0 + attempt
                    _LOGGER.warning("Deezer rate limit: status=429 path=%s retry_in=%.1fs", path, delay)
                    last_error = httpx.HTTPStatusError(
                        "Deezer rate limit reached", request=response.request, response=response
                    )
                    if attempt < 2:
                        sleep(delay)
                        continue
                    raise HTTPException(503, "Deezer rate limit reached; retry shortly")
                if response.status_code in {500, 502, 503, 504} and attempt < 2:
                    _LOGGER.warning("Deezer upstream error: status=%s path=%s attempt=%s", response.status_code, path, attempt + 1)
                    last_error = httpx.HTTPStatusError(
                        f"Deezer returned HTTP {response.status_code}",
                        request=response.request,
                        response=response,
                    )
                    sleep(0.5 * (attempt + 1))
                    continue

                response.raise_for_status()
                data = response.json()
                if not isinstance(data, dict) or data.get("error"):
                    error = data.get("error") if isinstance(data, dict) else "invalid JSON payload"
                    _LOGGER.warning("Deezer API error payload: path=%s error=%s", path, str(error)[:240])
                    raise ValueError(f"Deezer API error: {str(error)[:180]}")

                # A short TTL collapses duplicate screen requests without
                # making search results or radio feeds stale for long.
                ttl = 60 if path.startswith("/track/") else 20
                _DEEZER_RESPONSE_CACHE[cache_key] = (monotonic() + ttl, data)
                if len(_DEEZER_RESPONSE_CACHE) > 500:
                    expired = [key for key, value in _DEEZER_RESPONSE_CACHE.items() if value[0] <= monotonic()]
                    for key in expired:
                        _DEEZER_RESPONSE_CACHE.pop(key, None)
                return json.loads(json.dumps(data))
            except HTTPException:
                raise
            except (httpx.HTTPError, ValueError) as exc:
                last_error = exc
                _LOGGER.warning(
                    "Deezer request failed: path=%s status=%s attempt=%s error=%s",
                    path, last_status, attempt + 1, str(exc)[:240],
                )
                if attempt < 2:
                    sleep(0.35 * (attempt + 1))
                    continue

        raise HTTPException(
            502,
            f"Deezer request failed after retries (upstream_status={last_status}): {last_error}",
        ) from last_error


def _serialize_stream_lookups(handler):
    @wraps(handler)
    def wrapped(*args, **kwargs):
        # A single Render instance should not fan out several uncached
        # YouTube Music lookups when the user skips tracks rapidly.
        with _STREAM_LOOKUP_LOCK:
            return handler(*args, **kwargs)
    return wrapped


def _cache_track(raw: dict, db: Session, *, commit: bool = True) -> CatalogTrack:
    artist = raw.get("artist") if isinstance(raw.get("artist"), dict) else {}
    album = raw.get("album") if isinstance(raw.get("album"), dict) else {}
    deezer_id = raw.get("id")
    if not isinstance(deezer_id, int):
        raise HTTPException(502, "Deezer track has no valid id")
    item = db.scalar(select(CatalogTrack).where(CatalogTrack.deezer_id == deezer_id))
    values = {
        "isrc": raw.get("isrc"),
        "title": str(raw.get("title") or "").strip(),
        "artist": str(artist.get("name") or "").strip(),
        "album": str(album.get("title") or "").strip(),
        "duration_sec": int(raw.get("duration") or 0),
        "cover_url": str(album.get("cover_xl") or album.get("cover_big") or album.get("cover_medium") or "") or None,
        "metadata_json": json.dumps(raw, ensure_ascii=False),
        "updated_at": datetime.utcnow(),
    }
    if not values["title"] or not values["artist"]:
        raise HTTPException(502, "Deezer returned incomplete track metadata")
    if item is None:
        try:
            with db.begin_nested():
                item = CatalogTrack(deezer_id=deezer_id, **values)
                db.add(item)
                db.flush()
        except IntegrityError:
            # A parallel search/feed request may have inserted this Deezer ID.
            item = db.scalar(select(CatalogTrack).where(CatalogTrack.deezer_id == deezer_id))
            if item is None:
                raise
            for key, value in values.items():
                setattr(item, key, value)
    else:
        for key, value in values.items():
            setattr(item, key, value)

    # Flush assigns the catalog ID without committing the caller's transaction.
    db.flush()
    known = {row.label for row in db.scalars(select(TrackLabel).where(TrackLabel.catalog_track_id == item.id)).all()}
    for label in _title_labels(item.title):
        if label not in known:
            db.add(TrackLabel(catalog_track_id=item.id, label=label, source="title_rule", confidence=0.95))
    if commit:
        db.commit()
        db.refresh(item)
    return item


def _cache_tracks(raw_tracks: list[dict], db: Session) -> list[CatalogTrack]:
    """Persist a page of provider candidates in one transaction.

    Recommendation results must already exist in the catalog before the client
    asks /stream; otherwise every next-track request depends on a fresh Deezer
    metadata lookup and can fail during a provider outage.
    """
    unique: dict[int, dict] = {}
    for raw in raw_tracks:
        deezer_id = raw.get("id") if isinstance(raw, dict) else None
        if (
            isinstance(deezer_id, int)
            and str(raw.get("title") or "").strip()
            and isinstance(raw.get("artist"), dict)
            and str(raw["artist"].get("name") or "").strip()
        ):
            unique[deezer_id] = raw
    items = [_cache_track(raw, db, commit=False) for raw in unique.values()]
    if items:
        db.commit()
        for item in items:
            db.refresh(item)
    return items


def _public_track(item: CatalogTrack) -> dict:
    raw = json.loads(item.metadata_json or "{}")
    artist = raw.get("artist") or {}
    album = raw.get("album") or {}
    return {
        "id": item.deezer_id, "title": item.title,
        "title_short": raw.get("title_short") or item.title,
        "isrc": item.isrc, "duration": item.duration_sec,
        "link": raw.get("link", ""), "preview": raw.get("preview", ""),
        # Preserve provider identity for synthetic YouTube Music catalog IDs.
        "provider": raw.get("provider", "deezer"),
        "videoId": raw.get("videoId"),
        "artist": {"id": artist.get("id"), "name": item.artist,
                   "picture_xl": artist.get("picture_xl", ""),
                   "picture_big": artist.get("picture_big", "")},
        "album": {"id": album.get("id"), "title": item.album,
                  "cover_xl": item.cover_url or "", "cover_big": item.cover_url or "",
                  "nb_tracks": album.get("nb_tracks")},
    }



def _youtube_candidate_to_raw(candidate: dict) -> dict | None:
    """Convert a YouTube Music song into FlowLy's numeric catalog identity.

    The synthetic ID is deterministic and lives in a separate high numeric
    namespace; the original YouTube video ID remains the playback identity.
    """
    video_id = str(candidate.get("videoId") or "").strip()
    title = str(candidate.get("title") or "").strip()
    artists = candidate.get("artists") or []
    if not artists and candidate.get("artist"):
        fallback_artist = candidate.get("artist")
        artists = [fallback_artist] if isinstance(fallback_artist, dict) else [{"name": fallback_artist}]
    artist = ", ".join(
        str(row.get("name") or "").strip()
        for row in artists if isinstance(row, dict) and row.get("name")
    )
    if not YT_ID.fullmatch(video_id) or not title or not artist:
        return None
    # Watch playlists (radio) use "length"/"thumbnail"; search results use
    # "duration"/"thumbnails".
    duration = _duration_seconds(
        candidate.get("duration_seconds") or candidate.get("duration") or candidate.get("length")
    )
    if not duration or duration <= 0:
        return None
    digest = hashlib.sha256(("yt:" + video_id).encode("utf-8")).hexdigest()
    synthetic_id = 8_000_000_000_000_000_000 + (int(digest[:15], 16) % 900_000_000_000_000_000)
    thumbnails = candidate.get("thumbnails") or candidate.get("thumbnail") or []
    cover = ""
    if thumbnails and isinstance(thumbnails[-1], dict):
        cover = str(thumbnails[-1].get("url") or "")
    album = candidate.get("album") or {}
    return {
        "id": synthetic_id, "title": title, "title_short": title,
        "isrc": None, "duration": duration, "link": "",
        "preview": "", "provider": "youtube_music", "videoId": video_id,
        "artist": {"id": None, "name": artist, "picture_xl": "", "picture_big": ""},
        "album": {"id": None, "title": str(album.get("name") or ""),
                  "cover_xl": cover, "cover_big": cover, "cover_medium": cover},
    }


def _youtube_search(query: str, limit: int) -> list[dict]:
    try:
        from ytmusicapi import YTMusic
        client = YTMusic(language=settings.ytmusic_language, location=settings.ytmusic_location)
        page_size = min(25, max(1, limit))
        candidates = client.search(query, filter="songs", limit=page_size)
        converted = [
            raw for candidate in candidates if isinstance(candidate, dict)
            for raw in [_youtube_candidate_to_raw(candidate)] if raw
        ]
        # Some regional queries are classified as videos rather than songs by
        # YouTube Music. Retry the general search only when song filtering
        # returned no usable catalog rows.
        if not converted:
            candidates = client.search(query, limit=page_size)
            converted = [
                raw for candidate in candidates if isinstance(candidate, dict)
                for raw in [_youtube_candidate_to_raw(candidate)] if raw
            ]
        _LOGGER.info(
            "YouTube Music search completed: query=%r candidates=%s usable=%s",
            query[:80], len(candidates), len(converted),
        )
        return converted
    except Exception as exc:
        _LOGGER.exception("YouTube Music search failed")
        raise HTTPException(503, "YouTube Music catalog is temporarily unavailable") from exc


def _youtube_chart(limit: int) -> list[dict]:
    try:
        from ytmusicapi import YTMusic
        chart = YTMusic(language=settings.ytmusic_language, location=settings.ytmusic_location).get_charts(
            country=settings.ytmusic_location
        )
        songs = chart.get("songs") or {}
        candidates = songs.get("results") or songs.get("items") or []
        if not candidates:
            candidates = chart.get("videos") or chart.get("trending") or []
        return [raw for candidate in candidates[:limit] if isinstance(candidate, dict)
                for raw in [_youtube_candidate_to_raw(candidate)] if raw]
    except Exception as exc:
        _LOGGER.exception("YouTube Music chart fallback failed")
        raise HTTPException(503, "Both Deezer and YouTube Music charts are unavailable") from exc


def _get_track(deezer_id: int, db: Session) -> CatalogTrack:
    item = db.scalar(select(CatalogTrack).where(CatalogTrack.deezer_id == deezer_id))
    return item if item is not None else _cache_track(_get_deezer(f"/track/{deezer_id}"), db)

@router.get("/search")
def search_tracks(
    q: str = Query(default="", max_length=200),
    limit: int = Query(default=25, ge=1, le=50),
    index: int = Query(default=0, ge=0, le=10000),
    provider: str = Query(default="deezer", pattern="^(all|deezer|youtube)$"),
    db: Session = Depends(get_db),
):
    if not q.strip():
        return {"data": []}
    output = []
    seen = set()
    deezer_failed = False
    if provider in {"all", "deezer"}:
        deezer_limit = max(1, limit // 2) if provider == "all" else limit
        try:
            data = _get_deezer("/search", {"q": q.strip(), "limit": deezer_limit, "index": index})
            for raw in data.get("data", []):
                if isinstance(raw, dict):
                    item = _cache_track(raw, db)
                    if item.deezer_id not in seen:
                        output.append(_public_track(item))
                        seen.add(item.deezer_id)
        except HTTPException:
            deezer_failed = True
            _LOGGER.warning("Deezer search unavailable; falling back to standalone YouTube Music catalog")
    # "deezer" remains the compatibility default, but it no longer makes
    # playback/search unavailable when Deezer blocks the Render IP.
    if provider == "youtube" or provider == "all" or (provider == "deezer" and (deezer_failed or not output)):
        candidates = _youtube_search(q.strip(), limit - len(output))
        for raw in candidates:
            item = _cache_track(raw, db)
            if item.deezer_id not in seen:
                result = _public_track(item)
                result["search_source"] = "youtube_music"
                output.append(result)
                seen.add(item.deezer_id)
            if len(output) >= limit:
                break
    return {"data": output[:limit], "providers": ["deezer", "youtube_music"] if provider in {"all", "deezer"} else ["youtube_music"]}


@router.get("/chart")
def chart_tracks(limit: int = Query(default=40, ge=1, le=100), db: Session = Depends(get_db)):
    try:
        data = _get_deezer("/chart/0/tracks", {"limit": limit})
        items = [_cache_track(raw, db) for raw in data.get("data", []) if isinstance(raw, dict)]
    except HTTPException:
        _LOGGER.warning("Deezer chart unavailable; using YouTube Music chart")
        items = [_cache_track(raw, db) for raw in _youtube_chart(limit)]
    return {"data": [_public_track(item) for item in items]}


@router.get("/track/{deezer_id}")
def track_details(deezer_id: int, db: Session = Depends(get_db)):
    return _public_track(_get_track(deezer_id, db))


def _duration_seconds(value) -> int | None:
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str) and ":" in value:
        try:
            total = 0
            for part in value.split(":"):
                total = total * 60 + int(part)
            return total
        except ValueError:
            return None
    return None


def _normalise(value: str) -> str:
    return re.sub(r"[^a-z0-9а-яё]+", " ", value.lower()).strip()


def _match_youtube_music(track: CatalogTrack) -> str:
    try:
        from ytmusicapi import YTMusic
        candidates = YTMusic().search(f"{track.artist} {track.title}", filter="songs", limit=15)
    except Exception as exc:
        raise HTTPException(503, f"YouTube Music matcher unavailable: {exc}") from exc
    expected_title, expected_artist = _normalise(track.title), _normalise(track.artist)
    ranked = []
    for candidate in candidates:
        if not isinstance(candidate, dict) or not candidate.get("videoId"):
            continue
        duration = _duration_seconds(candidate.get("duration_seconds") or candidate.get("duration"))
        if duration is None or abs(duration - track.duration_sec) > 5:
            continue
        title_score = SequenceMatcher(None, expected_title, _normalise(str(candidate.get("title") or ""))).ratio()
        artists = candidate.get("artists") or []
        artist_text = " ".join(str(item.get("name", "")) for item in artists if isinstance(item, dict))
        artist_score = SequenceMatcher(None, expected_artist, _normalise(artist_text)).ratio()
        if title_score >= 0.60 and artist_score >= 0.35:
            ranked.append((title_score * 0.65 + artist_score * 0.35, str(candidate["videoId"])))
    if not ranked:
        raise HTTPException(404, "No YouTube Music match within five seconds of the Deezer duration")
    video_id = sorted(ranked, reverse=True)[0][1]
    if not YT_ID.fullmatch(video_id):
        raise HTTPException(502, "YouTube Music returned an invalid video id")
    return video_id


@router.get("/track/{deezer_id}/stream")
@_serialize_stream_lookups
def track_stream_id(
    deezer_id: int,
    refresh: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    track = _get_track(deezer_id, db)
    if refresh:
        track.yt_video_id = None
        db.commit()
    if not track.yt_video_id:
        metadata = json.loads(track.metadata_json or "{}")
        if metadata.get("provider") == "youtube_music" and YT_ID.fullmatch(str(metadata.get("videoId") or "")):
            track.yt_video_id = str(metadata["videoId"])
        else:
            track.yt_video_id = _match_youtube_music(track)
        track.updated_at = datetime.utcnow()
        db.commit()
        db.refresh(track)
    # Only an ID crosses the API boundary; audio URLs and bytes never do.
    return {"deezer_id": track.deezer_id, "yt_video_id": track.yt_video_id,
            "title": track.title, "artist": track.artist, "duration_sec": track.duration_sec}


@router.get("/track/{deezer_id}/lyrics")
def track_lyrics(deezer_id: int, db: Session = Depends(get_db)):
    track = _get_track(deezer_id, db)
    cached = db.scalar(select(LyricsCache).where(LyricsCache.track_id == track.id))
    ttl = timedelta(days=max(1, settings.music_cache_ttl_days))
    if cached is not None and datetime.utcnow() - cached.updated_at < ttl:
        if cached.not_found:
            raise HTTPException(404, "Lyrics not found")
        return {"deezer_id": deezer_id, "plain_lyrics": cached.plain_lyrics, "synced_lyrics": cached.synced_lyrics}
    params = {"track_name": track.title, "artist_name": track.artist,
              "album_name": track.album, "duration": str(track.duration_sec)}
    try:
        response = httpx.get(settings.lrclib_api_base_url.rstrip("/") + "/api/get", params=params, timeout=10, headers={"User-Agent": "FlowLy/1.0"})
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"LRCLIB request failed: {exc}") from exc
    if response.status_code == 404:
        if cached is None:
            cached = LyricsCache(track_id=track.id)
            db.add(cached)
        cached.not_found = True
        cached.plain_lyrics = cached.synced_lyrics = None
        cached.updated_at = datetime.utcnow()
        db.commit()
        raise HTTPException(404, "Lyrics not found")
    if response.status_code == 429:
        raise HTTPException(503, "LRCLIB rate limit reached")
    if response.status_code != 200:
        raise HTTPException(502, f"LRCLIB HTTP {response.status_code}")
    payload = response.json()
    plain, synced = payload.get("plainLyrics"), payload.get("syncedLyrics")
    if not plain and not synced:
        if cached is None:
            cached = LyricsCache(track_id=track.id)
            db.add(cached)
        cached.not_found = True
        cached.updated_at = datetime.utcnow()
        db.commit()
        raise HTTPException(404, "Lyrics not found")
    if cached is None:
        cached = LyricsCache(track_id=track.id)
        db.add(cached)
    cached.plain_lyrics, cached.synced_lyrics = plain, synced
    cached.not_found = False
    cached.updated_at = datetime.utcnow()
    db.commit()
    return {"deezer_id": deezer_id, "plain_lyrics": plain, "synced_lyrics": synced}


def _lastfm(method: str, params: dict) -> dict:
    if not settings.lastfm_api_key:        raise HTTPException(503, "LASTFM_API_KEY is not configured")
    query = {"method": method, "api_key": settings.lastfm_api_key, "format": "json", **params}
    try:
        response = httpx.get("https://ws.audioscrobbler.com/2.0/", params=query, timeout=6)
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, f"Last.fm request failed: {exc}") from exc
    if not isinstance(data, dict) or data.get("error"):
        raise HTTPException(502, "Last.fm returned an invalid response")
    return data


def _deezer_match(title: str, artist: str, db: Session) -> dict | None:
    data = _get_deezer("/search", {"q": f"{artist} {title}", "limit": 10}, timeout=3)
    candidates = [raw for raw in data.get("data", []) if isinstance(raw, dict)]
    ranked: list[tuple[float, float, float, dict]] = []
    expected_title, expected_artist = _normalise(title), _normalise(artist)
    for raw in candidates:
        raw_artist = raw.get("artist") if isinstance(raw.get("artist"), dict) else {}
        title_score = SequenceMatcher(
            None, expected_title, _normalise(str(raw.get("title") or ""))
        ).ratio()
        artist_score = SequenceMatcher(
            None, expected_artist, _normalise(str(raw_artist.get("name") or ""))
        ).ratio()
        combined = title_score * 0.62 + artist_score * 0.38
        if title_score >= 0.58 and artist_score >= 0.45:
            ranked.append((combined, title_score, artist_score, raw))
    if not ranked:
        return None
    ranked.sort(key=lambda item: item[0], reverse=True)
    best = ranked[0]
    if best[0] < 0.62:
        return None
    return _public_track(_cache_track(best[3], db))


def _youtube_radio_tracks(track: CatalogTrack, limit: int, db: Session) -> list[dict]:
    """Resolve related tracks through YouTube Music when Deezer is unavailable."""
    if limit <= 0:
        return []
    metadata = json.loads(track.metadata_json or "{}")
    video_id = track.yt_video_id or str(metadata.get("videoId") or "")
    if not isinstance(video_id, str) or not YT_ID.fullmatch(video_id):
        video_id = _match_youtube_music(track)
    try:
        from ytmusicapi import YTMusic
        playlist = YTMusic(
            language=settings.ytmusic_language,
            location=settings.ytmusic_location,
        ).get_watch_playlist(videoId=video_id, limit=min(50, limit + 5))
    except Exception as exc:
        _LOGGER.warning("YouTube Music radio unavailable: %s", str(exc)[:240])
        return []

    candidates = playlist.get("tracks") or playlist.get("videos") or []
    mapped = []
    seen = {track.deezer_id}
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        raw = _youtube_candidate_to_raw(candidate)
        if raw is None or raw["id"] in seen:
            continue
        seen.add(raw["id"])
        try:
            mapped.append(_public_track(_cache_track(raw, db)))
        except (HTTPException, IntegrityError):
            db.rollback()
            continue
        if len(mapped) >= limit:
            break
    return mapped


@router.get("/track/{deezer_id}/similar")
@_serialize_similar_requests
def track_similar(deezer_id: int, limit: int = Query(default=20, ge=1, le=50), db: Session = Depends(get_db)):
    track = _get_track(deezer_id, db)
    cached = db.scalar(select(RecommendationCache).where(RecommendationCache.track_id == track.id))
    ttl = timedelta(days=max(1, settings.music_cache_ttl_days))
    if cached is not None and datetime.utcnow() - cached.updated_at < ttl:
        cached_data = json.loads(cached.similar_json)
        cached_tags = json.loads(cached.tags_json)
        # Empty cache results are retried instead of pinning a one-item queue.
        if cached_data and (cached_tags or not settings.lastfm_api_key):
            return {"deezer_id": deezer_id, "data": cached_data[:limit], "tags": cached_tags}

    mapped = []
    tags = []
    if settings.lastfm_api_key:
        try:
            similar_data = _lastfm("track.getSimilar", {
                "artist": track.artist, "track": track.title, "limit": str(limit)
            })
            tag_data = _lastfm("track.getTopTags", {
                "artist": track.artist, "track": track.title
            })
            similar_raw = ((similar_data.get("similartracks") or {}).get("track") or [])
            tags_raw = ((tag_data.get("toptags") or {}).get("tag") or [])
            if isinstance(similar_raw, dict):
                similar_raw = [similar_raw]
            if isinstance(tags_raw, dict):
                tags_raw = [tags_raw]
            for item in similar_raw[:limit]:
                if not isinstance(item, dict):
                    continue
                artist_data = item.get("artist") or {}
                title = str(item.get("name") or "").strip()
                artist = str(artist_data.get("name") or "").strip()
                if not title or not artist:
                    continue
                try:
                    result = _deezer_match(title, artist, db)
                except HTTPException:
                    result = None
                if result:
                    mapped.append(result)
            tags = [
                {"name": str(item.get("name", "")), "count": int(item.get("count") or 0)}
                for item in tags_raw if isinstance(item, dict) and item.get("name")
            ]
        except Exception as exc:
            _LOGGER.warning("Last.fm recommendations unavailable: %s", str(exc)[:240])
    else:
        try:
            radio_data = _get_deezer(f"/track/{deezer_id}/radio", {"limit": limit})
            for item in radio_data.get("data", [])[:limit]:
                if isinstance(item, dict):
                    try:
                        mapped.append(_public_track(_cache_track(item, db)))
                    except HTTPException:
                        continue
        except HTTPException as exc:
            _LOGGER.warning("Deezer radio unavailable; using YouTube Music: %s", exc.detail)

    # Last.fm results cannot be resolved through Deezer while the upstream
    # blocks Render. Fill missing recommendations from YouTube Music radio.
    if len(mapped) < limit:
        try:
            fallback = _youtube_radio_tracks(track, limit - len(mapped), db)
            known = {int(item.get("id", 0)) for item in mapped}
            mapped.extend(item for item in fallback if int(item.get("id", 0)) not in known)
        except Exception as exc:
            _LOGGER.warning("YouTube Music recommendation fallback failed: %s", str(exc)[:240])

    if cached is None:
        cached = RecommendationCache(track_id=track.id)
        db.add(cached)
    cached.similar_json = json.dumps(mapped, ensure_ascii=False)
    cached.tags_json = json.dumps(tags, ensure_ascii=False)
    cached.updated_at = datetime.utcnow()
    db.commit()
    return {"deezer_id": deezer_id, "data": mapped[:limit], "tags": tags}
