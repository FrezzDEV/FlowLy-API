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
from sqlalchemy import delete, insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from .config import settings
from . import playback_errors, stream_match
from .db import get_db
from .music_models import CatalogTrack, LyricsCache, RecommendationCache, TrackLabel

router = APIRouter(prefix="/api/v1", tags=["music catalog"])
router.include_router(stream_match.router)
router.include_router(playback_errors.router)
_SIMILAR_CACHE_LOCK = tuple(Lock() for _ in range(128))
_STREAM_LOOKUP_LOCK = tuple(Lock() for _ in range(128))
_DEEZER_REQUEST_LOCK = Lock()
_DEEZER_RESPONSE_CACHE: dict[tuple, tuple[float, dict]] = {}
_DEEZER_LAST_REQUEST_AT = 0.0
_LOGGER = logging.getLogger(__name__)


def _serialize_similar_requests(handler):
    @wraps(handler)
    def wrapped(*args, **kwargs):
        # The free Render service runs one instance; serialize cache misses so
        # simultaneous requests do not fan out into duplicate Last.fm lookups.
        key = kwargs.get("deezer_id", args[0] if args else 0)
        with _SIMILAR_CACHE_LOCK[hash(key) % 128]:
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
                    _LOGGER.error("Deezer access denied: status=403 path=%s", path)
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
                    raise ValueError("Invalid Deezer response")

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
                    path, last_status, attempt + 1, type(exc).__name__,
                )
                if attempt < 2:
                    sleep(0.35 * (attempt + 1))
                    continue

        raise HTTPException(
            502,
            f"Deezer request failed after retries (upstream_status={last_status})",
        ) from last_error


def _serialize_stream_lookups(handler):
    @wraps(handler)
    def wrapped(*args, **kwargs):
        # A single Render instance should not fan out several uncached
        # YouTube Music lookups when the user skips tracks rapidly.
        key = kwargs.get("deezer_id", args[0] if args else 0)
        with _STREAM_LOOKUP_LOCK[hash(key) % 128]:
            return handler(*args, **kwargs)
    return wrapped


def _cache_track(raw: dict, db: Session, *, commit: bool = True) -> CatalogTrack:
    items = _cache_tracks([raw], db, commit=commit)
    if not items:
        raise HTTPException(502, "Incomplete track metadata")
    return items[0]


def _track_values(raw: dict, previous: CatalogTrack | None) -> dict:
    # A page can contain public previews from a prior radio request. Preserve
    # provider details absent from these previews, especially rank and genre.
    if previous is not None:
        old = json.loads(previous.metadata_json or "{}")
        raw = {**old, **raw}
        for field in ("artist", "album", "metadata"):
            if isinstance(old.get(field), dict) and isinstance(raw.get(field), dict):
                raw[field] = {**old[field], **raw[field]}
    artist = raw["artist"]
    album = raw.get("album") if isinstance(raw.get("album"), dict) else {}
    return {
        "isrc": raw.get("isrc"),
        "title": str(raw["title"]).strip(),
        "artist": str(artist["name"]).strip(),
        "album": str(album.get("title") or "").strip(),
        "duration_sec": int(raw.get("duration") or 0),
        "cover_url": str(album.get("cover_xl") or album.get("cover_big") or album.get("cover_medium") or "") or None,
        "metadata_json": json.dumps(raw, ensure_ascii=False),
    }


def _cache_tracks(raw_tracks: list[dict], db: Session, *, commit: bool = True) -> list[CatalogTrack]:
    """Read and write the whole page in batches, with at most one commit."""
    unique = {}
    for raw in raw_tracks:
        if (isinstance(raw, dict) and type(raw.get("id")) is int
                and str(raw.get("title") or "").strip() and isinstance(raw.get("artist"), dict)
                and str(raw["artist"].get("name") or "").strip()):
            unique[raw["id"]] = raw
    if not unique:
        return []
    query = select(CatalogTrack).where(CatalogTrack.deezer_id.in_(list(unique)))
    items = {row.deezer_id: row for row in db.scalars(query)}
    additions = []
    relabel = set()
    changed = False
    for key in sorted(unique):
        previous = items.get(key)
        values = _track_values(unique[key], previous)
        if previous is None:
            additions.append({"deezer_id": key, **values})
        elif previous.metadata_json != values["metadata_json"]:
            if previous.title != values["title"]:
                relabel.add(previous.id)
            for field, value in values.items():
                setattr(previous, field, value)
            changed = True
    if additions:
        # Competing searches may discover the same track. Only the insertion
        # winner generates its labels. A single re-read includes both winners.
        dialect_insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
        stmt = dialect_insert(CatalogTrack).values(additions).on_conflict_do_nothing(
            index_elements=[CatalogTrack.deezer_id]
        ).returning(CatalogTrack.id)
        inserted = set(db.scalars(stmt))
        items.update((row.deezer_id, row) for row in db.scalars(query))
        changed = True
    else:
        inserted = set()
    if relabel:
        db.execute(delete(TrackLabel).where(
            TrackLabel.catalog_track_id.in_(relabel), TrackLabel.source == "title_rule"
        ))
    labels = [
        dict(catalog_track_id=row.id, label=label, source="title_rule", confidence=0.95)
        for row in items.values() if row.id in inserted or row.id in relabel
        for label in _title_labels(row.title)
    ]
    if labels:
        db.execute(insert(TrackLabel), labels)
    if changed:
        db.flush()
        if commit:
            db.commit()
            items = {row.deezer_id: row for row in db.scalars(query)}
    return [items[key] for key in unique]


def _public_track(item: CatalogTrack) -> dict:
    raw = json.loads(item.metadata_json or "{}")
    artist = raw.get("artist") if isinstance(raw.get("artist"), dict) else {}
    album = raw.get("album") if isinstance(raw.get("album"), dict) else {}
    metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    ranking = {key: raw[key] for key in ("rank", "genre") if key in raw}
    if metadata:
        ranking["metadata"] = {key: metadata[key] for key in ("version_type", "is_ai_generated") if key in metadata}
    return {
        "id": item.deezer_id, "title": item.title,
        **ranking,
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
                  **({"genre": album["genre"]} if "genre" in album else {}),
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
    duration = _duration_seconds(candidate.get("duration_seconds") or candidate.get("duration"))
    if not duration or duration <= 0:
        return None
    digest = hashlib.sha256(("yt:" + video_id).encode("utf-8")).hexdigest()
    synthetic_id = 8_000_000_000_000_000_000 + (int(digest[:15], 16) % 900_000_000_000_000_000)
    thumbnails = candidate.get("thumbnails") or []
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
        page_size = min(500, max(1, limit))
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
            "YouTube Music search completed: candidates=%s usable=%s",
            len(candidates), len(converted),
        )
        return converted
    except Exception as exc:
        _LOGGER.warning("YouTube Music search failed: %s", type(exc).__name__)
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


def _get_track(deezer_id: int, db: Session, *, commit: bool = True) -> CatalogTrack:
    item = db.scalar(select(CatalogTrack).where(CatalogTrack.deezer_id == deezer_id))
    return item if item is not None else _cache_track(_get_deezer(f"/track/{deezer_id}"), db, commit=commit)

@router.get("/search")
def search_tracks(
    q: str = Query(default="", max_length=200),
    limit: int = Query(default=25, ge=1, le=50),
    index: int = Query(default=0, ge=0, le=10000),
    provider: str = Query(default="deezer", pattern="^(all|deezer|youtube)$"),
    db: Session = Depends(get_db),
    cursor: str | None = None,
):
    q = q.strip()
    if not q:
        return {"data": []}
    split = max(1, limit // 2) if provider == "all" else limit
    # New clients remember each catalog position, even if a source disappears
    # between pages. Keep index-only requests usable during sustained outages.
    if cursor is not None:
        if not re.fullmatch(r"[0-9]{1,5}:[0-9]{1,3}", cursor):
            raise HTTPException(422, "Invalid search cursor")
        d_offset, y_offset = map(int, cursor.split(":"))
        if d_offset > 10000 or y_offset > 500:
            raise HTTPException(422, "Search cursor out of range")
    else:
        d_offset = index * split // limit if provider != "youtube" else 0
        y_offset = index - d_offset if provider == "all" else (index if provider == "youtube" else 0)

    def deezer_page(offset):
        # One extra result distinguishes a full final page from a continuation.
        data = _get_deezer("/search", {"q": q, "limit": limit + 1, "index": offset})
        return [item for item in data.get("data", []) if isinstance(item, dict)]

    deezer, youtube = [], []
    if provider != "youtube":
        try:
            deezer = deezer_page(d_offset)
        except HTTPException:
            _LOGGER.warning("Deezer search unavailable")
        if cursor is None and not deezer:
            y_offset = index
    if (provider in {"youtube", "all"} or not deezer) and y_offset < 500:
        try:
            end = min(500, y_offset + limit + 1)
            youtube = _youtube_search(q, end)[y_offset:end]
        except HTTPException:
            if not deezer:
                raise
    if cursor is None and provider == "all" and not youtube and deezer and d_offset != index:
        d_offset = index
        deezer = deezer_page(d_offset)

    d_count = min(len(deezer), max(split, limit - len(youtube)))
    y_count = min(len(youtube), limit - d_count)
    page = deezer[:d_count] + youtube[:y_count]
    d_offset += d_count
    y_offset += y_count
    output = []
    for item in _cache_tracks(page, db):
        row = _public_track(item)
        if row["provider"] == "youtube_music":
            row["search_source"] = "youtube_music"
        output.append(row)
    has_more = d_offset <= 10000 and (d_count < len(deezer) or y_count < len(youtube))
    return {
        "data": output,
        "providers": ["youtube_music"] if provider == "youtube" else ["deezer", "youtube_music"],
        "has_more": has_more,
        "next_cursor": f"{d_offset}:{y_offset}" if has_more else None,
    }


@router.get("/chart")
def chart_tracks(limit: int = Query(default=40, ge=1, le=100), db: Session = Depends(get_db)):
    try:
        data = _get_deezer("/chart/0/tracks", {"limit": limit})
        items = _cache_tracks(data.get("data", []), db)
    except HTTPException:
        _LOGGER.warning("Deezer chart unavailable; using YouTube Music chart")
        items = _cache_tracks(_youtube_chart(limit), db)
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
    return re.sub(r"[\W_]+", " ", value.casefold()).strip()


def _version_markers(title: str) -> set[str]:
    return set(re.findall(r"\b(?:live|concert|acoustic|unplugged|remix|cover|slowed|nightcore|instrumental)\b", title))


def _match_youtube_music(track: CatalogTrack) -> str:
    try:
        from ytmusicapi import YTMusic
        candidates = YTMusic().search(f"{track.artist} {track.title}", filter="songs", limit=15)
    except Exception as exc:
        raise HTTPException(503, "YouTube Music matcher unavailable") from exc
    expected_title, expected_artist = _normalise(track.title), _normalise(track.artist)
    if not expected_title or not expected_artist:
        raise HTTPException(404, "No usable track identity")
    ranked = []
    for candidate in candidates:
        if not isinstance(candidate, dict) or not candidate.get("videoId"):
            continue
        duration = _duration_seconds(candidate.get("duration_seconds") or candidate.get("duration"))
        if duration is None or abs(duration - track.duration_sec) > 5:
            continue
        title = _normalise(str(candidate.get("title") or ""))
        if _version_markers(title) != _version_markers(expected_title):
            continue
        title_score = SequenceMatcher(None, expected_title, title).ratio()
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
    # A temporary lookup failure must not evict an existing mapping.
    if refresh or not track.yt_video_id:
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
        raise HTTPException(502, "LRCLIB request failed") from exc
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
    if not settings.lastfm_api_key:
        raise HTTPException(503, "LASTFM_API_KEY is not configured")
    query = {"method": method, "api_key": settings.lastfm_api_key, "format": "json", **params}
    try:
        response = httpx.get("https://ws.audioscrobbler.com/2.0/", params=query, timeout=6)
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, "Last.fm request failed") from exc
    if not isinstance(data, dict) or data.get("error"):
        raise HTTPException(502, "Last.fm returned an invalid response")
    return data


def _deezer_match(title: str, artist: str) -> dict | None:
    data = _get_deezer("/search", {"q": f"{artist} {title}", "limit": 10}, timeout=3)
    candidates = [raw for raw in data.get("data", []) if isinstance(raw, dict)]
    ranked: list[tuple[float, float, float, dict]] = []
    expected_title, expected_artist = _normalise(title), _normalise(artist)
    if not expected_title or not expected_artist:
        return None
    for raw in candidates:
        raw_artist = raw.get("artist") if isinstance(raw.get("artist"), dict) else {}
        candidate_title = _normalise(str(raw.get("title") or ""))
        if _version_markers(candidate_title) != _version_markers(expected_title):
            continue
        title_score = SequenceMatcher(None, expected_title, candidate_title).ratio()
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
    return best[3]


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
        _LOGGER.warning("YouTube Music radio unavailable: %s", type(exc).__name__)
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
        mapped.append(raw)
        if len(mapped) >= limit:
            break
    return mapped


@router.get("/track/{deezer_id}/similar")
@_serialize_similar_requests
def track_similar(deezer_id: int, limit: int = Query(default=20, ge=1, le=50), db: Session = Depends(get_db)):
    track = _get_track(deezer_id, db)
    cached = db.scalar(select(RecommendationCache).where(RecommendationCache.track_id == track.id))
    ttl = timedelta(days=max(1, settings.music_cache_ttl_days))
    cached_data, cached_tags = [], []
    if cached is not None and datetime.utcnow() - cached.updated_at < ttl:
        cached_data = json.loads(cached.similar_json)
        cached_tags = json.loads(cached.tags_json)
        # Empty cache results are retried instead of pinning a one-item queue.
        if len(cached_data) >= limit and (cached_tags or not settings.lastfm_api_key):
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
                    result = _deezer_match(title, artist)
                except HTTPException:
                    result = None
                if result:
                    mapped.append(result)
            tags = [
                {"name": str(item.get("name", "")), "count": int(item.get("count") or 0)}
                for item in tags_raw if isinstance(item, dict) and item.get("name")
            ]
        except Exception as exc:
            _LOGGER.warning("Last.fm recommendations unavailable: %s", type(exc).__name__)
    else:
        try:
            radio_data = _get_deezer(f"/track/{deezer_id}/radio", {"limit": limit})
            mapped = [row for row in radio_data.get("data", [])[:limit]
                      if isinstance(row, dict) and row.get("id") != deezer_id]
        except HTTPException as exc:
            _LOGGER.warning("Deezer radio unavailable; using YouTube Music: %s", exc.detail)

    # Last.fm results cannot be resolved through Deezer while the upstream
    # blocks Render. Fill missing recommendations from YouTube Music radio.
    if len(mapped) < limit:
        try:
            fallback = _youtube_radio_tracks(track, limit - len(mapped), db)
            mapped.extend(item for item in fallback if item.get("id") != deezer_id)
        except Exception as exc:
            _LOGGER.warning("YouTube Music recommendation fallback failed: %s", type(exc).__name__)

    # Persist related tracks and the recommendation snapshot together. Preserve
    # earlier useful results if a partial upstream outage returns fewer tracks.
    mapped = [_public_track(row) for row in _cache_tracks(mapped, db, commit=False)]
    if len(cached_data) > len(mapped):
        if mapped:
            db.commit()
        return {"deezer_id": deezer_id, "data": cached_data[:limit], "tags": tags or cached_tags}
    if cached is None:
        cached = RecommendationCache(track_id=track.id)
        db.add(cached)
    cached.similar_json = json.dumps(mapped, ensure_ascii=False)
    tags = tags or cached_tags
    cached.tags_json = json.dumps(tags, ensure_ascii=False)
    cached.updated_at = datetime.utcnow()
    db.commit()
    return {"deezer_id": deezer_id, "data": mapped[:limit], "tags": tags}
