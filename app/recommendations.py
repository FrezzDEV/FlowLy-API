import hashlib
import json
import re
import secrets
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .auth import create_access_token, current_user, hash_password
from .db import get_db
from .models import AnonymousDevice, User, UserEvent, UserFilterSettings, UserTasteProfile, UserDiscoveryPreferences
from .music_models import CatalogTrack, RecommendationCache, TrackAiReport, TrackLabel
from .music_catalog import _cache_tracks, _get_deezer, _get_track, _public_track, track_similar

router = APIRouter(prefix="/api/v1", tags=["recommendations and identity"])


DISCOVERY_TAGS = {"ai", "hardstyle", "hardtekk", "slowed", "speed_up", "reverb", "nightcore", "phonk", "funk", "remix", "cover", "parody", "mashup", "acoustic", "live", "instrumental"}
TAG_PATTERNS = {
    "ai": r"\b(ai generated|made with ai|suno|udio|ai cover)\b",
    "hardstyle": r"\bhard ?style\b", "hardtekk": r"\bhard ?tekk\b",
    "slowed": r"\bslowed\b", "speed_up": r"\b(speed ?up|sped ?up)\b",
    "reverb": r"\breverb\b", "nightcore": r"\bnightcore\b",
    "phonk": r"\bphonk\b", "funk": r"\bfunk\b",
    "remix": r"\b(remix|rework|bootleg)\b", "cover": r"\b(cover|tribute)\b",
    "parody": r"\bparody\b", "mashup": r"\bmash ?up\b",
    "acoustic": r"\b(acoustic|unplugged)\b", "live": r"\b(live|concert)\b",
    "instrumental": r"\binstrumental\b",
}


class DiscoveryPreferencesIn(BaseModel):
    preferred_artists: list[str] = Field(default_factory=list, max_length=50)
    excluded_tags: list[str] = Field(default_factory=list, max_length=30)


class AiReportIn(BaseModel):
    reason: str = Field(default="suspected_ai", pattern=r"^(suspected_ai|incorrect_metadata|other)$")
    details: str | None = Field(default=None, max_length=1000)


def _get_or_create_user_row(model, user_id: int, db: Session):
    """Race-safe get-or-create for one-row-per-user settings/profile tables.

    A nested transaction confines a concurrent unique-key violation to a
    savepoint, so the request's outer SQLAlchemy session remains usable.
    """
    row = db.scalar(select(model).where(model.user_id == user_id))
    if row is not None:
        return row

    try:
        with db.begin_nested():
            row = model(user_id=user_id)
            db.add(row)
            db.flush()
        # Persist default rows even on read-only GET endpoints.
        db.commit()
        db.refresh(row)
        return row
    except IntegrityError:
        # Another request created the row between SELECT and INSERT.
        row = db.scalar(select(model).where(model.user_id == user_id))
        if row is None:
            raise
        return row


def _get_discovery_preferences(user_id: int, db: Session) -> UserDiscoveryPreferences:
    return _get_or_create_user_row(UserDiscoveryPreferences, user_id, db)


@router.get("/me/discovery-preferences")
def get_discovery_preferences(user: User = Depends(current_user), db: Session = Depends(get_db)):
    prefs = _get_discovery_preferences(user.id, db)
    return {"preferred_artists": json.loads(prefs.preferred_artists_json or "[]"), "excluded_tags": json.loads(prefs.excluded_tags_json or "[]")}


@router.put("/me/discovery-preferences")
def set_discovery_preferences(data: DiscoveryPreferencesIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    prefs = _get_discovery_preferences(user.id, db)
    artists = list(dict.fromkeys(" ".join(name.split()) for name in data.preferred_artists if name.strip()))[:50]
    tags = sorted(set(data.excluded_tags) & DISCOVERY_TAGS)
    prefs.preferred_artists_json = json.dumps(artists, ensure_ascii=False)
    prefs.excluded_tags_json = json.dumps(tags, ensure_ascii=False)
    prefs.updated_at = datetime.utcnow()
    db.commit()
    return {"preferred_artists": artists, "excluded_tags": tags}


@router.get("/artists/search")
def search_artists(q: str = Query(min_length=1, max_length=100), limit: int = Query(default=20, ge=1, le=30)):
    result = _get_deezer("/search/artist", {"q": q.strip(), "limit": limit})
    return {"data": [{"id": item.get("id"), "name": item.get("name"), "picture": item.get("picture_medium") or item.get("picture_big")} for item in result.get("data", []) if isinstance(item, dict) and item.get("id")]}


# One listener's report is not proof: a track is marked once this many agree, a
# report is confirmed, or its own title says it was generated.
AI_REPORTS_TO_MARK = 3


@router.get("/tracks/ai-flags")
def ai_flags(ids: str = Query(min_length=1, max_length=1000), db: Session = Depends(get_db)):
    wanted = [int(part) for part in ids.split(",")[:50]
              if re.fullmatch(r"[0-9]{1,19}", part.strip()) and int(part) <= 2**63 - 1]
    return {"ids": sorted(_ai_ids(wanted, db))}


def _ai_ids(wanted: list[int], db: Session) -> set[int]:
    if not wanted:
        return set()
    reported = db.execute(
        select(CatalogTrack.deezer_id, TrackAiReport.user_id, TrackAiReport.status)
        .join(TrackAiReport, TrackAiReport.catalog_track_id == CatalogTrack.id)
        .where(CatalogTrack.deezer_id.in_(wanted), TrackAiReport.status.in_(("pending", "confirmed")))
    ).all()
    users: dict[int, set[int]] = defaultdict(set)
    flagged: set[int] = set()
    for deezer_id, user_id, status in reported:
        users[deezer_id].add(user_id)
        if status == "confirmed":
            flagged.add(deezer_id)
    flagged.update(deezer_id for deezer_id, listeners in users.items() if len(listeners) >= AI_REPORTS_TO_MARK)
    flagged.update(db.scalars(
        select(CatalogTrack.deezer_id)
        .join(TrackLabel, TrackLabel.catalog_track_id == CatalogTrack.id)
        .where(CatalogTrack.deezer_id.in_(wanted), TrackLabel.label == "ai")
    ).all())
    return flagged


@router.post("/tracks/{deezer_id}/report-ai")
def report_ai_track(deezer_id: int, data: AiReportIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    track = _get_track(deezer_id, db)
    existing = db.scalar(select(TrackAiReport.id).where(TrackAiReport.catalog_track_id == track.id, TrackAiReport.user_id == user.id, TrackAiReport.status == "pending"))
    if existing:
        return {"accepted": True, "duplicate": True}
    db.add(TrackAiReport(catalog_track_id=track.id, user_id=user.id, reason=data.reason, details=data.details))
    db.commit()
    return {"accepted": True, "duplicate": False}


EVENT_TYPES = {"play", "complete", "skip", "like", "unlike", "repeat", "playlist_add", "dislike"}
REACTIONS = {"like", "unlike", "dislike"}
EVENT_WEIGHTS = {
    "play": 0.10, "complete": 1.20, "skip": -0.60, "like": 3.00,
    "unlike": -1.50, "repeat": 0.70, "playlist_add": 1.50, "dislike": -3.00,
}


class AnonymousAuthIn(BaseModel):
    device_id: str = Field(min_length=36, max_length=36)
    device_secret: str = Field(min_length=32, max_length=256)


class AnonymousAuthOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user_id: int
    is_anonymous: bool = True


class AnonymousUpgradeIn(BaseModel):
    email: EmailStr
    username: str = Field(min_length=2, max_length=32, pattern=r"^[A-Za-z0-9_.-]+$")
    password: str = Field(min_length=8, max_length=128)


class AnonymousMergeIn(BaseModel):
    device_id: str = Field(min_length=36, max_length=36)
    device_secret: str = Field(min_length=32, max_length=256)


class EventIn(BaseModel):
    event_id: str = Field(min_length=36, max_length=36)
    deezer_id: int = Field(gt=0, le=2**63 - 1)
    event_type: str
    source: str | None = Field(default=None, max_length=32)
    played_ms: int = Field(default=0, ge=0, le=86400000)
    duration_ms: int = Field(default=0, ge=0, le=86400000)
    occurred_at: datetime | None = None


class EventBatchIn(BaseModel):
    events: list[EventIn] = Field(min_length=1, max_length=100)


def _device_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@router.post("/auth/anonymous", response_model=AnonymousAuthOut)
def anonymous_auth(data: AnonymousAuthIn, db: Session = Depends(get_db)):
    try:
        uuid.UUID(data.device_id)
    except ValueError as exc:
        raise HTTPException(422, "device_id must be a UUID") from exc
    device = db.scalar(select(AnonymousDevice).where(AnonymousDevice.device_id == data.device_id))
    secret_hash = _device_hash(data.device_secret)
    if device is not None:
        if not secrets.compare_digest(device.device_secret_hash, secret_hash):
            raise HTTPException(401, "Invalid device credentials")
        device.last_seen_at = datetime.utcnow()
        db.commit()
        user = db.get(User, device.user_id)
        if user is None:
            raise HTTPException(401, "Anonymous profile no longer exists")
    else:
        suffix = uuid.uuid4().hex
        user = User(
            email=f"guest-{suffix}@anonymous.flowly.invalid",
            username=f"guest_{suffix[:16]}",
            password_hash=hash_password(secrets.token_urlsafe(48)),
        )
        db.add(user)
        db.flush()
        db.add(AnonymousDevice(
            device_id=data.device_id,
            device_secret_hash=secret_hash,
            user_id=user.id,
        ))
        db.add(UserFilterSettings(user_id=user.id))
        db.commit()
        db.refresh(user)
    return AnonymousAuthOut(access_token=create_access_token(user.id), user_id=user.id)


@router.post("/auth/upgrade", response_model=dict)
def upgrade_anonymous(data: AnonymousUpgradeIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    device = db.scalar(select(AnonymousDevice).where(AnonymousDevice.user_id == user.id))
    if device is None:
        raise HTTPException(409, "This account is not an anonymous device profile")
    if db.scalar(select(User).where(User.email == data.email, User.id != user.id)):
        raise HTTPException(409, "Email already exists")
    if db.scalar(select(User).where(User.username == data.username, User.id != user.id)):
        raise HTTPException(409, "Username already exists")
    user.email = data.email
    user.username = data.username
    user.password_hash = hash_password(data.password)
    # The device identity has been claimed by a registered account. Remove
    # the guest-only credential so it cannot later re-authenticate as a guest.
    db.delete(device)
    db.commit()
    return {"ok": True, "user_id": user.id, "history_preserved": True}


@router.post("/auth/merge-anonymous")
def merge_anonymous_profile(
    data: AnonymousMergeIn,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    try:
        uuid.UUID(data.device_id)
    except ValueError as exc:
        raise HTTPException(422, "device_id must be a UUID") from exc
    device = db.scalar(select(AnonymousDevice).where(AnonymousDevice.device_id == data.device_id))
    if device is None:
        return {"merged_events": 0, "already_claimed": True}
    if not secrets.compare_digest(device.device_secret_hash, _device_hash(data.device_secret)):
        raise HTTPException(401, "Invalid device credentials")

    guest_user_id = device.user_id
    if guest_user_id == user.id:
        db.delete(device)
        db.commit()
        return {"merged_events": 0, "already_claimed": True}

    moved = db.execute(
        update(UserEvent).where(UserEvent.user_id == guest_user_id).values(user_id=user.id)
    )
    db.execute(delete(UserTasteProfile).where(UserTasteProfile.user_id == guest_user_id))
    guest_filters = db.scalar(select(UserFilterSettings).where(UserFilterSettings.user_id == guest_user_id))
    account_filters = db.scalar(select(UserFilterSettings).where(UserFilterSettings.user_id == user.id))
    if guest_filters is not None:
        if account_filters is None:
            guest_filters.user_id = user.id
        else:
            db.delete(guest_filters)
    db.delete(device)
    db.commit()

    artists, genres, _ = _taste(user.id, db)
    profile = _get_or_create_user_row(UserTasteProfile, user.id, db)
    profile.artist_weights_json = json.dumps(artists, ensure_ascii=False)
    profile.genre_weights_json = json.dumps(genres, ensure_ascii=False)
    profile.updated_at = datetime.utcnow()
    db.commit()
    return {"merged_events": max(0, moved.rowcount or 0), "history_preserved": True}


@router.post("/events/batch")
def ingest_events(data: EventBatchIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    accepted = 0
    duplicates = 0
    missing_tracks = []
    unknown_event_ids = []
    processed_event_ids = []
    # Validate the entire request before any writes. A catalog miss must not
    # implicitly commit part of a batch that is going to be rejected.
    validated = []
    for event in data.events:
        if event.event_type not in EVENT_TYPES:
            raise HTTPException(422, f"Unsupported event_type: {event.event_type}")
        try:
            validated.append((str(uuid.UUID(event.event_id)), event))
        except ValueError as exc:
            raise HTTPException(422, "event_id must be a UUID") from exc

    seen = set(db.scalars(select(UserEvent.event_key).where(
        UserEvent.event_key.in_([key for key, _ in validated])
    )))
    known_tracks = {track.deezer_id: track for track in db.scalars(
        select(CatalogTrack).where(CatalogTrack.deezer_id.in_([event.deezer_id for _, event in validated]))
    )}
    rows = []
    for event_uuid, event in validated:
        if event_uuid in seen:
            duplicates += 1
            processed_event_ids.append(event_uuid)
            continue
        try:
            if event.deezer_id not in known_tracks:
                known_tracks[event.deezer_id] = _get_track(event.deezer_id, db, commit=False)
            track = known_tracks[event.deezer_id]
        except HTTPException:
            missing_tracks.append(event.deezer_id)
            unknown_event_ids.append(event_uuid)
            continue
        occurred_at = event.occurred_at or datetime.utcnow()
        if occurred_at.tzinfo is not None:
            occurred_at = occurred_at.astimezone(timezone.utc).replace(tzinfo=None)
        now = datetime.utcnow()
        if occurred_at < now - timedelta(days=90) or occurred_at > now + timedelta(minutes=10):
            occurred_at = now
        rows.append(dict(
            event_key=event_uuid, user_id=user.id, catalog_track_id=track.id,
            event_type=event.event_type, source=event.source, played_ms=event.played_ms,
            duration_ms=event.duration_ms, created_at=occurred_at,
        ))
        seen.add(event_uuid)
        processed_event_ids.append(event_uuid)
    if rows:
        # Process concurrent retries without per-row savepoints. Build the profile
        # inside the same transaction so a failed calculation rolls back the batch.
        insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
        statement = insert(UserEvent).values(rows).on_conflict_do_nothing(
            index_elements=[UserEvent.event_key]
        ).returning(UserEvent.id)
        accepted = len(db.scalars(statement).all())
        duplicates += len(rows) - accepted
        artists, genres, _ = _taste(user.id, db)
        weights = dict(
            artist_weights_json=json.dumps(artists, ensure_ascii=False),
            genre_weights_json=json.dumps(genres, ensure_ascii=False),
            updated_at=datetime.utcnow(),
        )
        db.execute(insert(UserTasteProfile).values(user_id=user.id, **weights)
                   .on_conflict_do_update(index_elements=[UserTasteProfile.user_id], set_=weights))
        db.commit()
    return {"accepted": accepted, "duplicates": duplicates, "unknown_tracks": missing_tracks, "unknown_event_ids": unknown_event_ids, "processed_event_ids": processed_event_ids}


def _event_signal(event: UserEvent) -> float:
    base = EVENT_WEIGHTS.get(event.event_type, 0.0)
    if event.event_type in {"play", "complete", "skip"} and event.duration_ms > 0:
        ratio = min(1.0, event.played_ms / event.duration_ms)
        if event.event_type == "skip":
            return -0.9 if ratio < 0.20 else -0.15
        if event.event_type in {"play", "complete"}:
            return base * (0.25 + ratio)
    return base


def _taste(user_id: int, db: Session) -> tuple[dict[str, float], dict[str, float], list[UserEvent]]:
    events = db.scalars(
        select(UserEvent).where(UserEvent.user_id == user_id)
        .order_by(UserEvent.created_at.desc(), UserEvent.id.desc()).limit(500)
    ).all()
    tracks = {track.id: track for track in db.scalars(
        select(CatalogTrack).where(CatalogTrack.id.in_({e.catalog_track_id for e in events}))
    ).all()} if events else {}
    tag_caches = {cache.track_id: cache for cache in db.scalars(
        select(RecommendationCache).where(
            RecommendationCache.track_id.in_({e.catalog_track_id for e in events})
        )
    ).all()} if events else {}
    artists: dict[str, float] = defaultdict(float)
    genres: dict[str, float] = defaultdict(float)
    now = datetime.utcnow()
    reacted = set()
    for event in events:
        if event.event_type in REACTIONS:
            if event.catalog_track_id in reacted:
                continue
            reacted.add(event.catalog_track_id)
        track = tracks.get(event.catalog_track_id)
        if track is None:
            continue
        age_days = max(0.0, (now - event.created_at).total_seconds() / 86400)
        decay = 0.5 ** (age_days / 30.0)
        signal = _event_signal(event) * decay
        artists[track.artist.casefold()] += signal
        try:
            metadata = json.loads(track.metadata_json or "{}")
            album = metadata.get("album") or {}
            genre = album.get("genre") or metadata.get("genre")
            if isinstance(genre, dict):
                genre = genre.get("name")
            if genre:
                genres[str(genre).casefold()] += signal
            cache = tag_caches.get(track.id)
            if cache is not None:
                for tag in json.loads(cache.tags_json or "[]"):
                    if isinstance(tag, dict) and tag.get("name"):
                        tag_name = str(tag["name"]).casefold()
                        tag_count = max(1, min(100, int(tag.get("count") or 1)))
                        genres[tag_name] += signal * (0.5 + tag_count / 200.0)
        except (TypeError, ValueError):
            pass
    return dict(artists), dict(genres), events


@router.get("/me/taste-profile")
def taste_profile(user: User = Depends(current_user), db: Session = Depends(get_db)):
    artists, genres, events = _taste(user.id, db)
    return {
        "user_id": user.id,
        "events_count": len(events),
        "top_artists": [{"name": name, "weight": round(weight, 4)} for name, weight in sorted(artists.items(), key=lambda x: x[1], reverse=True)[:20] if weight > 0],
        "top_genres": [{"name": name, "weight": round(weight, 4)} for name, weight in sorted(genres.items(), key=lambda x: x[1], reverse=True)[:20] if weight > 0],
        "updated_at": datetime.utcnow().isoformat(),
    }


def _passes_filters(track: dict, filters: UserFilterSettings, seen_isrc: set[str]) -> bool:
    title = str(track.get("title") or "").casefold()
    album = track.get("album") if isinstance(track.get("album"), dict) else {}
    artist = track.get("artist") if isinstance(track.get("artist"), dict) else {}
    metadata = f"{title} {str(album.get('title') or '').casefold()} {str(artist.get('name') or '').casefold()}"
    for tag in getattr(filters, "excluded_tags", set()):
        pattern = TAG_PATTERNS.get(tag)
        if pattern and re.search(pattern, metadata):
            return False
    if filters.hide_remixes and re.search(r"\b(remix|remixed|rework|bootleg)\b", metadata): return False
    if filters.hide_covers and re.search(r"\b(cover|tribute)\b", metadata): return False
    if filters.hide_parodies and re.search(r"\b(parody|parod(y|ies))\b", metadata): return False
    if filters.hide_ai and re.search(TAG_PATTERNS["ai"], metadata): return False
    if not filters.allow_live and re.search(r"\b(live|concert)\b", metadata): return False
    if not filters.allow_acoustic and re.search(r"\b(acoustic|unplugged)\b", metadata): return False
    if not filters.allow_clean and re.search(r"\b(clean version|radio edit)\b", metadata): return False
    raw = track.get("metadata") if isinstance(track.get("metadata"), dict) else {}
    excluded = getattr(filters, "excluded_tags", set())
    if (filters.hide_ai or "ai" in excluded) and raw.get("is_ai_generated") is True: return False
    version = str(raw.get("version_type") or "").casefold()
    if version in excluded: return False
    if not filters.allow_studio and version == "studio": return False
    if not filters.allow_clean and version == "clean": return False
    if not filters.allow_live and version == "live": return False
    if not filters.allow_acoustic and version == "acoustic": return False
    if filters.hide_remixes and version == "remix": return False
    if filters.hide_covers and version == "cover": return False
    if filters.hide_parodies and version == "parody": return False
    isrc = str(track.get("isrc") or "").strip().upper()
    if filters.hide_duplicates and isrc and isrc in seen_isrc: return False
    if isrc: seen_isrc.add(isrc)
    return True


def _get_user_filters(user_id: int, db: Session) -> UserFilterSettings:
    filters = _get_or_create_user_row(UserFilterSettings, user_id, db)
    prefs = _get_discovery_preferences(user_id, db)
    filters.excluded_tags = set(json.loads(prefs.excluded_tags_json or "[]"))
    filters.preferred_artists = {name.casefold() for name in json.loads(prefs.preferred_artists_json or "[]")}
    return filters


_RUSSIAN_TAG_MARKERS = (
    "russian", "russia", "русский", "русская", "русское", "русскоязыч",
    "russian rap", "russian hip hop", "russian hip-hop", "russian pop",
    "русский рэп", "русский хип-хоп",
)


def _has_cyrillic(value: object) -> bool:
    return bool(re.search(r"[А-Яа-яЁёІіЇїЄєҐґ]", str(value or "")))


def _is_russian_tag(name: object) -> bool:
    tag = re.sub(r"[^a-zа-яё0-9]+", " ", str(name or "").casefold()).strip()
    return any(marker in tag for marker in _RUSSIAN_TAG_MARKERS)


def _regional_match_score(track: dict, language: str, regional_candidate: bool) -> float:
    if language not in {"ru", "uk"}:
        return 0.0
    if regional_candidate:
        return 1.0
    artist = track.get("artist") if isinstance(track.get("artist"), dict) else {}
    album = track.get("album") if isinstance(track.get("album"), dict) else {}
    artist_name = str(artist.get("name") or "")
    title = str(track.get("title") or "")
    album_title = str(album.get("title") or "")
    if _has_cyrillic(artist_name):
        return 1.0
    if _has_cyrillic(title):
        return 0.9
    if _has_cyrillic(album_title):
        return 0.65
    artist_country = str(artist.get("country") or "").casefold()
    if artist_country in {"russia", "ru", "ukraine", "ua", "belarus", "by", "kazakhstan", "kz"}:
        return 1.0
    return 0.0


def _apply_exclusions(candidates: dict[int, dict], filters: UserFilterSettings,
                      user_id: int, db: Session) -> set[int]:
    """Drop blocked tracks before either radio pass. Only active likes bypass recency."""
    if not candidates:
        return set()
    ids = list(candidates)
    if filters.hide_ai or "ai" in getattr(filters, "excluded_tags", set()):
        for key in _ai_ids(ids, db):
            candidates.pop(key, None)
    reactions = (
        select(CatalogTrack.deezer_id, UserEvent.event_type,
               func.row_number().over(
                   partition_by=UserEvent.catalog_track_id,
                   order_by=(UserEvent.created_at.desc(), UserEvent.id.desc()),
               ).label("position"))
        .join(UserEvent, UserEvent.catalog_track_id == CatalogTrack.id)
        .where(UserEvent.user_id == user_id, CatalogTrack.deezer_id.in_(ids),
               UserEvent.event_type.in_(REACTIONS))
        .subquery()
    )
    latest = dict(db.execute(
        select(reactions.c.deezer_id, reactions.c.event_type).where(reactions.c.position == 1)
    ).all())
    for key, reaction in latest.items():
        if reaction == "dislike":
            candidates.pop(key, None)
    return {key for key, reaction in latest.items() if reaction == "like"}


def _candidate_pool(
    user: User,
    db: Session,
    limit: int,
    language: str = "ru",
) -> tuple[list[dict], dict]:
    artists, genres, events = _taste(user.id, db)
    seeds = []
    latest = {}
    for event in events:
        if event.event_type in REACTIONS:
            latest.setdefault(event.catalog_track_id, event.event_type)
    for event in events:
        current = latest.get(event.catalog_track_id)
        if current == "dislike" or (event.event_type == "like" and current != "like"):
            continue
        if event.event_type in {"like", "complete", "repeat", "playlist_add", "play"}:
            if event.catalog_track_id not in seeds:
                seeds.append(event.catalog_track_id)
        if len(seeds) >= 2:
            break
    seed_tracks = db.scalars(
        select(CatalogTrack).where(CatalogTrack.id.in_(seeds)).order_by(CatalogTrack.id)
    ).all() if seeds else []

    candidates: dict[int, dict] = {}
    candidate_affinity: dict[int, float] = {}
    regional_candidate_ids: set[int] = set()
    seed_candidate_ids: set[int] = set()
    seed_failures = 0

    prefs = _get_discovery_preferences(user.id, db)
    preferred_names = json.loads(prefs.preferred_artists_json or "[]")
    for preferred_name in preferred_names[:12]:
        try:
            artist_search = _get_deezer("/search/artist", {"q": preferred_name, "limit": 3})
            for artist_row in artist_search.get("data", []):
                artist_id = artist_row.get("id") if isinstance(artist_row, dict) else None
                if not isinstance(artist_id, int):
                    continue
                radio = _get_deezer(f"/artist/{artist_id}/radio", {"limit": min(30, max(10, limit))})
                for index, item in enumerate(radio.get("data", [])):
                    if not isinstance(item, dict) or not isinstance(item.get("id"), int):
                        continue
                    candidates[item["id"]] = item
                    seed_candidate_ids.add(item["id"])
                    candidate_affinity[item["id"]] = max(
                        candidate_affinity.get(item["id"], 0.0),
                        max(0.7, 1.0 - index / max(1, len(radio.get("data", []))) * 0.3),
                    )
        except Exception:
            seed_failures += 1

    for seed in seed_tracks:
        try:
            raw_metadata = json.loads(seed.metadata_json or "{}")
        except (TypeError, ValueError):
            raw_metadata = {}
        seed_artist = raw_metadata.get("artist") if isinstance(raw_metadata.get("artist"), dict) else {}
        seed_artist_id = seed_artist.get("id")

        # Deezer's track radio is generated from the server's region. Querying
        # the seed artist's Smart Radio as well adds artist-neighbour candidates,
        # which is especially important for Russian-language catalog seeds.
        if isinstance(seed_artist_id, int) and seed_artist_id > 0:
            try:
                artist_radio = _get_deezer(
                    f"/artist/{seed_artist_id}/radio",
                    {"limit": min(30, max(10, limit))},
                )
                radio_items = artist_radio.get("data", [])
                for index, item in enumerate(radio_items):
                    if not isinstance(item, dict) or not isinstance(item.get("id"), int):
                        continue
                    candidates[item["id"]] = item
                    seed_candidate_ids.add(item["id"])
                    affinity = max(0.65, 1.0 - index / max(1, len(radio_items)) * 0.35)
                    candidate_affinity[item["id"]] = max(
                        candidate_affinity.get(item["id"], 0.0), affinity
                    )
            except Exception:
                seed_failures += 1

        try:
            result = track_similar(seed.deezer_id, 5, db)
            similar_items = result.get("data", [])
            russian_tags = any(
                _is_russian_tag(tag.get("name"))
                for tag in result.get("tags", [])
                if isinstance(tag, dict)
            )
            for index, item in enumerate(similar_items):
                if not isinstance(item, dict) or not isinstance(item.get("id"), int):
                    continue
                candidates[item["id"]] = item
                seed_candidate_ids.add(item["id"])
                affinity = 1.0 - (index / max(1, len(similar_items)))
                candidate_affinity[item["id"]] = max(
                    candidate_affinity.get(item["id"], 0.0), affinity
                )
                if russian_tags:
                    regional_candidate_ids.add(item["id"])
        except Exception:
            seed_failures += 1

    # Keep the global chart as a cold-start/outage fallback only. Mixing it
    # into a working seed radio dilutes regional recommendations with tracks
    # selected for the backend server's geography.
    if not seed_tracks or not candidates:
        try:
            chart = _get_deezer(
                "/chart/0/tracks",
                {"limit": min(100, max(40, limit * 3))},
            )
            for raw in chart.get("data", []):
                if isinstance(raw, dict) and isinstance(raw.get("id"), int):
                    candidates.setdefault(raw["id"], raw)
                    candidate_affinity.setdefault(raw["id"], 0.05)
        except Exception:
            pass

    recent_ids = {event.catalog_track_id for event in events[:40]}
    recent_deezer_ids = {
        row.deezer_id
        for row in db.scalars(
            select(CatalogTrack).where(CatalogTrack.id.in_(recent_ids))
        ).all()
    } if recent_ids else set()
    filters = _get_user_filters(user.id, db)
    liked_deezer_ids = _apply_exclusions(candidates, filters, user.id, db)
    seen_isrc: set[str] = set()
    ranked = []
    for item in candidates.values():
        deezer_id = item.get("id")
        if deezer_id in recent_deezer_ids and deezer_id not in liked_deezer_ids:
            continue
        if not _passes_filters(item, filters, seen_isrc):
            continue
        artist = str((item.get("artist") or {}).get("name") or "").casefold()
        artist_weight = max(0.0, artists.get(artist, 0.0))
        artist_score = min(1.0, artist_weight / 5.0)
        if artist in getattr(filters, "preferred_artists", set()):
            artist_score = 1.0
        similarity_score = candidate_affinity.get(deezer_id, 0.0)
        popularity = float(item.get("rank") or 0)
        popularity_score = min(1.0, popularity / 1000000.0)
        album = item.get("album") if isinstance(item.get("album"), dict) else {}
        genre = album.get("genre") or item.get("genre")
        if isinstance(genre, dict):
            genre = genre.get("name")
        genre_score = (
            min(1.0, max(0.0, genres.get(str(genre).casefold(), 0.0)) / 3.0)
            if genre else 0.0
        )
        novelty_score = 1.0 if artist_weight <= 0 else max(0.1, 1.0 - artist_score)
        exploration_score = 1.0 if artist not in artists else 0.25
        regional_score = _regional_match_score(
            item,
            language,
            deezer_id in regional_candidate_ids,
        )

        if language in {"ru", "uk"}:
            score = (
                artist_score * 0.25
                + similarity_score * 0.20
                + genre_score * 0.10
                + popularity_score * 0.05
                + novelty_score * 0.10
                + exploration_score * 0.05
                + regional_score * 0.25
            )
        else:
            score = (
                artist_score * 0.30
                + similarity_score * 0.25
                + genre_score * 0.10
                + popularity_score * 0.05
                + novelty_score * 0.15
                + exploration_score * 0.15
            )
        ranked.append((score, item))

    ranked.sort(key=lambda pair: pair[0], reverse=True)
    output = []
    remaining = [item for _, item in ranked]
    while remaining:
        chosen_index = next(
            (
                index for index, item in enumerate(remaining)
                if len(output) < 2
                or str((item.get("artist") or {}).get("name") or "").casefold()
                != str((output[-1].get("artist") or {}).get("name") or "").casefold()
            ),
            0,
        )
        output.append(remaining.pop(chosen_index))

    return output, {
        "seed_count": len(seed_tracks),
        "seed_failures": seed_failures,
        "candidate_count": len(candidates),
        "personalized_ids": seed_candidate_ids,
    }


@router.get("/recommendations/feed")
def recommendation_feed(
    limit: int = Query(default=30, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1000),
    language: str = Query(default="ru", pattern="^(ru|uk|en)$"),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    # Varying the provider window with the offset changes ranks on earlier pages.
    pool, diagnostics = _candidate_pool(user, db, 100, language=language)
    page = pool[offset:offset + limit]
    cached_page = _cache_tracks(page, db)
    return {
        "data": [_public_track(item) for item in cached_page],
        "limit": limit, "offset": offset, "has_more": offset + limit < len(pool),
        "personalized": any(item.deezer_id in diagnostics["personalized_ids"] for item in cached_page),
    }


@router.get("/recommendations/discover")
def recommendation_discover(
    limit: int = Query(default=30, ge=1, le=100),
    language: str = Query(default="ru", pattern="^(ru|uk|en)$"),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    pool, diagnostics = _candidate_pool(user, db, limit * 2, language=language)
    # Discover intentionally favours less familiar artists while retaining taste relevance.
    artists, _, events = _taste(user.id, db)
    fresh = [item for item in pool if str((item.get("artist") or {}).get("name") or "").casefold() not in artists]
    known = [item for item in pool if str((item.get("artist") or {}).get("name") or "").casefold() in artists]
    selected = (fresh + known)[:limit]
    cached_page = _cache_tracks(selected, db)
    return {
        "data": [_public_track(item) for item in cached_page], "mode": "discovery",
        "personalized": any(item.deezer_id in diagnostics["personalized_ids"] for item in cached_page),
    }


@router.get("/tracks/{deezer_id}/radio")
def track_radio(
    deezer_id: int,
    limit: int = Query(default=30, ge=1, le=100),
    language: str = Query(default="ru", pattern="^(ru|uk|en)$"),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    seed = db.scalar(select(CatalogTrack).where(CatalogTrack.deezer_id == deezer_id))
    if seed is None:
        seed = _get_track(deezer_id, db)

    candidates: dict[int, dict] = {}
    affinities: dict[int, float] = {}
    regional_ids: set[int] = set()
    seed_metadata = {}
    try:
        seed_metadata = json.loads(seed.metadata_json or "{}")
    except (TypeError, ValueError):
        pass
    seed_artist = seed_metadata.get("artist") if isinstance(seed_metadata.get("artist"), dict) else {}
    seed_artist_id = seed_artist.get("id")

    # Artist Radio is a second, region-sensitive candidate source. It helps
    # avoid returning only the server region's global track-radio results.
    if isinstance(seed_artist_id, int) and seed_artist_id > 0:
        try:
            artist_radio = _get_deezer(
                f"/artist/{seed_artist_id}/radio",
                {"limit": min(50, max(20, limit))},
            )
            rows = artist_radio.get("data", [])
            for index, item in enumerate(rows):
                if not isinstance(item, dict) or not isinstance(item.get("id"), int):
                    continue
                candidates[item["id"]] = item
                affinities[item["id"]] = max(
                    affinities.get(item["id"], 0.0),
                    max(0.65, 1.0 - index / max(1, len(rows)) * 0.35),
                )
                if _regional_match_score(item, language, False) > 0:
                    regional_ids.add(item["id"])
        except Exception:
            pass

    try:
        similar = track_similar(deezer_id, min(50, max(1, limit)), db)
        rows = similar.get("data", [])
        for index, item in enumerate(rows):
            if not isinstance(item, dict) or not isinstance(item.get("id"), int):
                continue
            candidates.setdefault(item["id"], item)
            affinity = 1.0 - index / max(1, len(rows))
            affinities[item["id"]] = max(affinities.get(item["id"], 0.0), affinity)
            if any(
                _is_russian_tag(tag.get("name"))
                for tag in similar.get("tags", [])
                if isinstance(tag, dict)
            ):
                regional_ids.add(item["id"])
    except Exception:
        pass

    if not candidates:
        try:
            raw = _get_deezer(f"/track/{deezer_id}/radio", {"limit": limit})
            rows = raw.get("data", [])
            for index, item in enumerate(rows):
                if not isinstance(item, dict) or not isinstance(item.get("id"), int):
                    continue
                candidates[item["id"]] = item
                affinities[item["id"]] = 1.0 - index / max(1, len(rows))
        except Exception:
            pass

    artists, _, events = _taste(user.id, db)
    source_artist = seed.artist.casefold()
    # Radio must not cycle through tracks the listener has just heard. The
    # event stream is already ordered newest-first by _taste().
    recent_play_event_ids = {
        event.catalog_track_id
        for event in events
        if event.event_type in {"play", "complete", "skip"}
    }
    recent_deezer_ids = {
        row.deezer_id
        for row in db.scalars(
            select(CatalogTrack).where(
                CatalogTrack.id.in_(recent_play_event_ids)
            )
        ).all()
    } if recent_play_event_ids else set()
    filters = _get_user_filters(user.id, db)
    _apply_exclusions(candidates, filters, user.id, db)
    seen_isrc: set[str] = set()
    ranked = []
    for deezer_track_id, item in candidates.items():
        artist_name = str((item.get("artist") or {}).get("name") or "")
        if (
            deezer_track_id == seed.deezer_id
            or deezer_track_id in recent_deezer_ids
            or not artist_name
            or artist_name.casefold() == source_artist
        ):
            continue
        if not _passes_filters(item, filters, seen_isrc):
            continue
        artist_weight = max(0.0, artists.get(artist_name.casefold(), 0.0))
        taste_score = min(1.0, artist_weight / 5.0)
        regional_score = _regional_match_score(
            item,
            language,
            deezer_track_id in regional_ids,
        )
        similarity_score = affinities.get(deezer_track_id, 0.0)
        if language in {"ru", "uk"}:
            score = taste_score * 0.25 + similarity_score * 0.30 + regional_score * 0.45
        else:
            score = taste_score * 0.55 + similarity_score * 0.45
        ranked.append((score, item))

    # Prefer different artists, but do not leave autoplay with an empty or
    # one-track queue when provider radio only returns tracks by the seed artist.
    # Fill the remaining slots with valid same-artist tracks as a last resort.
    if len(ranked) < min(5, limit):
        ranked_ids = {
            int(item.get("id", 0))
            for _, item in ranked
            if isinstance(item, dict)
        }
        fallback_seen_isrc = set(seen_isrc)
        for candidate_id, item in candidates.items():
            artist_name = str((item.get("artist") or {}).get("name") or "")
            if (
                candidate_id == seed.deezer_id
                or candidate_id in ranked_ids
                or candidate_id in recent_deezer_ids
                or not artist_name
                or not _passes_filters(item, filters, fallback_seen_isrc)
            ):
                continue
            ranked.append((affinities.get(candidate_id, 0.0) * 0.25, item))
            ranked_ids.add(candidate_id)
            if len(ranked) >= limit:
                break

    ranked.sort(key=lambda pair: pair[0], reverse=True)
    data = [item for _, item in ranked[:limit]]
    cached_page = _cache_tracks(data, db)
    return {"seed_deezer_id": deezer_id, "data": [_public_track(item) for item in cached_page]}

