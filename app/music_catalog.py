import json
import re
from functools import wraps
from threading import Lock
from datetime import datetime, timedelta
from difflib import SequenceMatcher

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import settings
from .db import get_db
from .music_models import CatalogPlayEvent, CatalogTrack, LyricsCache, RecommendationCache

router = APIRouter(prefix="/api/v1", tags=["music catalog"])
_SIMILAR_CACHE_LOCK = Lock()


def _serialize_similar_requests(handler):
    @wraps(handler)
    def wrapped(*args, **kwargs):
        # The free Render service runs one instance; serialize cache misses so
        # simultaneous requests do not fan out into duplicate Last.fm lookups.
        with _SIMILAR_CACHE_LOCK:
            return handler(*args, **kwargs)
    return wrapped


YT_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")


def _get_deezer(path: str, params: dict | None = None) -> dict:
    try:
        response = httpx.get(settings.deezer_api_base_url.rstrip("/") + path, params=params, timeout=12, headers={"User-Agent": "FlowLy/1.0"})
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, f"Deezer request failed: {exc}") from exc
    if not isinstance(data, dict) or data.get("error"):
        raise HTTPException(502, "Deezer returned an invalid response")
    return data


def _cache_track(raw: dict, db: Session) -> CatalogTrack:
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
        item = CatalogTrack(deezer_id=deezer_id, **values)
        db.add(item)
    else:
        for key, value in values.items():
            setattr(item, key, value)
    db.commit()
    db.refresh(item)
    return item


def _public_track(item: CatalogTrack) -> dict:
    raw = json.loads(item.metadata_json or "{}")
    artist = raw.get("artist") or {}
    album = raw.get("album") or {}
    return {
        "id": item.deezer_id, "title": item.title,
        "title_short": raw.get("title_short") or item.title,
        "isrc": item.isrc, "duration": item.duration_sec,
        "link": raw.get("link", ""), "preview": raw.get("preview", ""),
        "artist": {"id": artist.get("id"), "name": item.artist,
                   "picture_xl": artist.get("picture_xl", ""),
                   "picture_big": artist.get("picture_big", "")},
        "album": {"id": album.get("id"), "title": item.album,
                  "cover_xl": item.cover_url or "", "cover_big": item.cover_url or "",
                  "nb_tracks": album.get("nb_tracks")},
    }


def _get_track(deezer_id: int, db: Session) -> CatalogTrack:
    item = db.scalar(select(CatalogTrack).where(CatalogTrack.deezer_id == deezer_id))
    return item if item is not None else _cache_track(_get_deezer(f"/track/{deezer_id}"), db)


@router.get("/search")
def search_tracks(
    q: str = Query(default="", max_length=200),
    limit: int = Query(default=25, ge=1, le=50),
    index: int = Query(default=0, ge=0, le=10000),
    db: Session = Depends(get_db),
):
    if not q.strip():
        return {"data": []}
    data = _get_deezer("/search", {"q": q.strip(), "limit": limit, "index": index})
    items = [_cache_track(raw, db) for raw in data.get("data", []) if isinstance(raw, dict)]
    return {"data": [_public_track(item) for item in items]}


@router.get("/chart")
def chart_tracks(limit: int = Query(default=40, ge=1, le=100), db: Session = Depends(get_db)):
    data = _get_deezer("/chart/0/tracks", {"limit": limit})
    items = [_cache_track(raw, db) for raw in data.get("data", []) if isinstance(raw, dict)]
    return {"data": [_public_track(item) for item in items]}


@router.get("/track/{deezer_id}")
def track_details(deezer_id: int, db: Session = Depends(get_db)):
    return _public_track(_get_track(deezer_id, db))


@router.post("/plays/{deezer_id}", status_code=202)
def record_catalog_play(deezer_id: int, db: Session = Depends(get_db)):
    """Record a real playback start for the app-wide popularity chart."""
    track = _get_track(deezer_id, db)
    db.add(CatalogPlayEvent(track_id=track.id))
    db.commit()
    return {"accepted": True}


@router.get("/chart/popular")
def popular_tracks(
    limit: int = Query(default=20, ge=1, le=50),
    days: int = Query(default=30, ge=1, le=365),
    db: Session = Depends(get_db),
):
    """Return tracks ranked by real FlowLy plays over the selected time window."""
    cutoff = datetime.utcnow() - timedelta(days=days)
    play_count = func.count(CatalogPlayEvent.id).label("play_count")
    rows = db.execute(
        select(CatalogTrack, play_count)
        .join(CatalogPlayEvent, CatalogPlayEvent.track_id == CatalogTrack.id)
        .where(CatalogPlayEvent.played_at >= cutoff)
        .group_by(CatalogTrack.id)
        .order_by(play_count.desc(), CatalogTrack.title.asc())
        .limit(limit)
    ).all()
    return {
        "data": [
            {**_public_track(track), "play_count": int(count)}
            for track, count in rows
        ],
        "window_days": days,
    }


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
    if not settings.lastfm_api_key:
        raise HTTPException(503, "LASTFM_API_KEY is not configured")
    query = {"method": method, "api_key": settings.lastfm_api_key, "format": "json", **params}
    try:
        response = httpx.get("https://ws.audioscrobbler.com/2.0/", params=query, timeout=10)
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, f"Last.fm request failed: {exc}") from exc
    if not isinstance(data, dict) or data.get("error"):
        raise HTTPException(502, "Last.fm returned an invalid response")
    return data


def _deezer_match(title: str, artist: str, db: Session) -> dict | None:
    data = _get_deezer("/search", {"q": f"{artist} {title}", "limit": 10})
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


@router.get("/track/{deezer_id}/similar")
@_serialize_similar_requests
def track_similar(deezer_id: int, limit: int = Query(default=20, ge=1, le=50), db: Session = Depends(get_db)):
    track = _get_track(deezer_id, db)
    cached = db.scalar(select(RecommendationCache).where(RecommendationCache.track_id == track.id))
    ttl = timedelta(days=max(1, settings.music_cache_ttl_days))
    if cached is not None and datetime.utcnow() - cached.updated_at < ttl:
        cached_tags = json.loads(cached.tags_json)
        if cached_tags or not settings.lastfm_api_key:
            return {"deezer_id": deezer_id, "data": json.loads(cached.similar_json), "tags": cached_tags}

    mapped = []
    tags = []
    if settings.lastfm_api_key:
        similar_data = _lastfm("track.getSimilar", {"artist": track.artist, "track": track.title, "limit": str(limit)})
        tag_data = _lastfm("track.getTopTags", {"artist": track.artist, "track": track.title})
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
            title, artist = str(item.get("name") or ""), str(artist_data.get("name") or "")
            if title and artist:
                try:
                    result = _deezer_match(title, artist, db)
                except HTTPException:
                    result = None
                if result:
                    mapped.append(result)
        tags = [{"name": str(item.get("name", "")), "count": int(item.get("count") or 0)} for item in tags_raw if isinstance(item, dict) and item.get("name")]
    else:
        # Keep recommendations functional without a Last.fm key; genre tags stay empty.
        radio_data = _get_deezer(f"/track/{deezer_id}/radio", {"limit": limit})
        radio_raw = radio_data.get("data", [])
        for item in radio_raw[:limit]:
            if isinstance(item, dict):
                try:
                    mapped.append(_public_track(_cache_track(item, db)))
                except HTTPException:
                    continue
    if cached is None:
        cached = RecommendationCache(track_id=track.id)
        db.add(cached)
    cached.similar_json = json.dumps(mapped, ensure_ascii=False)
    cached.tags_json = json.dumps(tags, ensure_ascii=False)
    cached.updated_at = datetime.utcnow()
    db.commit()
    return {"deezer_id": deezer_id, "data": mapped, "tags": tags}
