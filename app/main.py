from datetime import datetime, timedelta
from collections import deque
from threading import Lock
from time import monotonic

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import func, inspect, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from .auth import create_access_token, current_user, hash_password, verify_password
from .config import settings
from .db import Base, engine, get_db, upgrade_catalog_deezer_id
from .models import (
    AppUpdate,
    Favorite,
    Follow,
    PlayHistory,
    Track,
    TrackComment,
    TrackLyrics,
    TrackMetadata,
    User,
    UserFilterSettings,
    UserStats,
)
from .schemas import (
    CommentIn,
    CommentOut,
    FilterSettingsIn,
    FilterSettingsOut,
    FollowOut,
    LyricsOut,
    ProfileUpdate,
    StatsOut,
    Token,
    TrackCreate,
    TrackMetadataIn,
    TrackOut,
    UpdateOut,
    UserCreate,
    UserOut,
)
from .theme_features import router as theme_features_router
from . import music_models  # Register catalog cache tables before create_all.
from .music_catalog import router as music_catalog_router
from .recommendations import router as recommendations_router
from .rooms import router as rooms_router

from .public_playlists import router as public_playlists_router
from .account_library import router as account_library_router
from .admin import router as admin_router
Base.metadata.create_all(bind=engine)
upgrade_catalog_deezer_id()
# create_all does not alter existing listening room tables.
if not any(c["name"] == "avatar" for c in inspect(engine).get_columns("listening_room_members")):
    with engine.begin() as connection:
        guard = "IF NOT EXISTS " if engine.dialect.name == "postgresql" else ""
        connection.exec_driver_sql(f"ALTER TABLE listening_room_members ADD COLUMN {guard}avatar VARCHAR(2048)")
app = FastAPI(title=settings.app_name, version="0.3.0")
app.include_router(theme_features_router)
app.include_router(music_catalog_router)
app.include_router(recommendations_router)
app.include_router(rooms_router)
app.include_router(public_playlists_router)
app.include_router(account_library_router)
app.include_router(admin_router)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list or ["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# A lightweight per-process guard for the single-instance free Render service.
# It limits accidental/public API abuse without adding a paid Redis dependency.
_RATE_LIMIT = 120
_RATE_WINDOW_SECONDS = 60.0
_rate_buckets: dict[tuple[str, str], deque[float]] = {}
_rate_lock = Lock()


@app.middleware("http")
async def limit_api_requests(request: Request, call_next):
    if request.url.path.startswith(("/api/v1/", "/api/v2/admin/")):
        client_ip = request.client.host if request.client else "unknown"
        # One shared Wi-Fi can have 20 listeners polling every 3 seconds.
        # Keep that traffic out of the account, search and login budget.
        polling = (request.url.path.startswith("/api/v1/rooms/")
                   and request.method in {"GET", "PUT"})
        if request.url.path == "/api/v1/playback/errors":
            group, limit = "diagnostics", 20
        elif polling:
            group, limit = "polling", 600
        else:
            group, limit = "default", _RATE_LIMIT
        now = monotonic()
        with _rate_lock:
            bucket = _rate_buckets.setdefault((client_ip, group), deque())
            while bucket and now - bucket[0] >= _RATE_WINDOW_SECONDS:
                bucket.popleft()
            if len(bucket) >= limit:
                retry_after = max(1, int(_RATE_WINDOW_SECONDS - (now - bucket[0])))
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Too many requests; retry shortly."},
                    headers={"Retry-After": str(retry_after)},
                )
            bucket.append(now)
            if len(_rate_buckets) > 5000:
                stale = [key for key, values in _rate_buckets.items()
                         if not values or now - values[-1] >= _RATE_WINDOW_SECONDS]
                for key in stale:
                    _rate_buckets.pop(key, None)
    return await call_next(request)


def _get_filters(user_id: int, db: Session) -> UserFilterSettings:
    filters = db.scalar(select(UserFilterSettings).where(UserFilterSettings.user_id == user_id))
    if filters is not None:
        return filters
    try:
        with db.begin_nested():
            filters = UserFilterSettings(user_id=user_id)
            db.add(filters)
            db.flush()
        db.commit()
        db.refresh(filters)
        return filters
    except IntegrityError:
        # Another request created this user's settings after our initial SELECT.
        filters = db.scalar(select(UserFilterSettings).where(UserFilterSettings.user_id == user_id))
        if filters is None:
            raise
        return filters


def _filter_tracks(tracks: list[Track], filters: UserFilterSettings, db: Session) -> list[Track]:
    if not tracks:
        return []
    metadata = db.scalars(select(TrackMetadata).where(TrackMetadata.track_id.in_([track.id for track in tracks]))).all()
    meta_by_track = {item.track_id: item for item in metadata}
    result: list[Track] = []
    seen_canonical: set[str] = set()
    priority = {"original": 0, "clean": 1, "studio": 1, "acoustic": 2, "live": 3, "cover": 4, "parody": 5, "remix": 6}
    if filters.originals_first:
        tracks = sorted(tracks, key=lambda t: priority.get(
            meta_by_track[t.id].version_type if t.id in meta_by_track else "original", 99
        ))
    for track in tracks:
        meta = meta_by_track.get(track.id)
        version = meta.version_type if meta else "original"
        is_ai = meta.is_ai_generated if meta else False
        if filters.hide_remixes and version == "remix": continue
        if filters.hide_covers and version == "cover": continue
        if filters.hide_parodies and version == "parody": continue
        if filters.hide_ai and is_ai: continue
        if version == "studio" and not filters.allow_studio: continue
        if version == "live" and not filters.allow_live: continue
        if version == "acoustic" and not filters.allow_acoustic: continue
        if version == "clean" and not filters.allow_clean: continue
        canonical = meta.canonical_id if meta else None
        if filters.hide_duplicates and canonical:
            if canonical in seen_canonical: continue
            seen_canonical.add(canonical)
        result.append(track)
    return result


@app.get("/health")
def health(db: Session = Depends(get_db)):
    try:
        db.execute(select(1))
        columns = inspect(engine).get_columns("catalog_tracks")
        deezer_column = next((column for column in columns if column["name"] == "deezer_id"), None)
        if deezer_column is None or deezer_column["type"].__class__.__name__.lower() != "bigint":
            raise HTTPException(503, "Catalog database schema is not ready")
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Database is unavailable") from exc
    return {
        "status": "ok",
        "service": "flowly-api",
        "version": "0.3.0",
        "database": "ok",
        "deezer_id_type": "bigint",
        "downloads_enabled": settings.downloads_enabled,
    }


@app.post("/api/v1/auth/register", response_model=UserOut, status_code=201)
def register(data: UserCreate, db: Session = Depends(get_db)):
    if db.scalar(select(User).where((User.email == data.email) | (User.username == data.username))):
        raise HTTPException(409, "Email or username already exists")
    user = User(email=data.email, username=data.username, password_hash=hash_password(data.password))
    db.add(user); db.commit(); db.refresh(user); _get_filters(user.id, db); return user


@app.post("/api/v1/auth/login", response_model=Token)
def login(form: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == form.username))
    if not user or not verify_password(form.password, user.password_hash):
        raise HTTPException(401, "Incorrect email or password", headers={"WWW-Authenticate": "Bearer"})
    return Token(access_token=create_access_token(user.id))


@app.get("/api/v1/me", response_model=UserOut)
def me(user: User = Depends(current_user)): return user


@app.patch("/api/v1/me", response_model=UserOut)
def update_me(data: ProfileUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    values = data.model_dump(exclude_unset=True)
    if "username" in values and db.scalar(select(User).where(User.username == values["username"], User.id != user.id)):
        raise HTTPException(409, "Username already exists")
    for key, value in values.items(): setattr(user, key, value)
    db.commit(); db.refresh(user); return user


@app.get("/api/v1/me/filters", response_model=FilterSettingsOut)
def get_filters(user: User = Depends(current_user), db: Session = Depends(get_db)): return _get_filters(user.id, db)


@app.put("/api/v1/me/filters", response_model=FilterSettingsOut)
def set_filters(data: FilterSettingsIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    filters = _get_filters(user.id, db)
    for key, value in data.model_dump().items(): setattr(filters, key, value)
    filters.updated_at = datetime.utcnow(); db.commit(); db.refresh(filters); return filters


@app.get("/api/v1/tracks", response_model=list[TrackOut])
def tracks(db: Session = Depends(get_db)):
    return list(db.scalars(select(Track).where(Track.is_published.is_(True)).order_by(Track.created_at.desc())))


@app.post("/api/v1/tracks", response_model=TrackOut, status_code=201)
def create_track(data: TrackCreate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    track = Track(**data.model_dump()); db.add(track); db.commit(); db.refresh(track); return track


@app.put("/api/v1/tracks/{track_id}/metadata", response_model=dict)
def set_track_metadata(track_id: int, data: TrackMetadataIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not db.get(Track, track_id): raise HTTPException(404, "Track not found")
    meta = db.scalar(select(TrackMetadata).where(TrackMetadata.track_id == track_id))
    if meta is None: meta = TrackMetadata(track_id=track_id); db.add(meta)
    for key, value in data.model_dump().items(): setattr(meta, key, value)
    db.commit(); return {"ok": True}


@app.get("/api/v1/recommendations", response_model=list[TrackOut])
def recommendations(user: User = Depends(current_user), db: Session = Depends(get_db)):
    filters = _get_filters(user.id, db)
    favorite_ids = set(db.scalars(select(Favorite.track_id).where(Favorite.user_id == user.id)).all())
    recent_ids = set(db.scalars(select(PlayHistory.track_id).where(PlayHistory.user_id == user.id).order_by(PlayHistory.played_at.desc()).limit(20)).all())
    items = list(db.scalars(select(Track).where(Track.is_published.is_(True)).order_by(Track.created_at.desc()).limit(100)))
    items.sort(key=lambda track: (0 if track.id in favorite_ids else 1 if track.id in recent_ids else 2, -track.created_at.timestamp()))
    return _filter_tracks(items, filters, db)[:50]


@app.get("/api/v1/tracks/{track_id}/related", response_model=list[TrackOut])
def related(track_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    source = db.get(Track, track_id)
    if not source: raise HTTPException(404, "Track not found")
    filters = _get_filters(user.id, db)
    items = list(db.scalars(select(Track).where(Track.is_published.is_(True), Track.id != track_id).order_by(Track.created_at.desc()).limit(50)))
    items.sort(key=lambda x: (0 if x.artist.lower() == source.artist.lower() else 1, -x.created_at.timestamp()))
    return _filter_tracks(items, filters, db)[:20]


@app.post("/api/v1/tracks/{track_id}/favorite")
def favorite(track_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not db.get(Track, track_id): raise HTTPException(404, "Track not found")
    fav = db.scalar(select(Favorite).where(Favorite.user_id == user.id, Favorite.track_id == track_id))
    if fav: db.delete(fav); liked = False
    else: db.add(Favorite(user_id=user.id, track_id=track_id)); liked = True
    db.commit(); return {"liked": liked}


@app.get("/api/v1/me/favorites", response_model=list[TrackOut])
def favorites(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return list(db.scalars(select(Track).join(Favorite, Favorite.track_id == Track.id).where(Favorite.user_id == user.id).order_by(Track.created_at.desc())))


@app.post("/api/v1/history/{track_id}")
def add_history(track_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not db.get(Track, track_id): raise HTTPException(404, "Track not found")
    db.add(PlayHistory(user_id=user.id, track_id=track_id)); db.commit(); return {"ok": True}


@app.get("/api/v1/me/history", response_model=list[TrackOut])
def history(user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(Track).join(PlayHistory, PlayHistory.track_id == Track.id).where(PlayHistory.user_id == user.id).order_by(PlayHistory.played_at.desc()).limit(100)).all()
    seen: set[int] = set(); result = []
    for row in rows:
        if row.id not in seen: seen.add(row.id); result.append(row)
    return result


@app.post("/api/v1/users/{user_id}/follow", response_model=FollowOut)
def follow(user_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if user.id == user_id: raise HTTPException(400, "You cannot follow yourself")
    if not db.get(User, user_id): raise HTTPException(404, "User not found")
    relation = db.scalar(select(Follow).where(Follow.follower_id == user.id, Follow.followed_id == user_id))
    if relation: db.delete(relation); following = False
    else: db.add(Follow(follower_id=user.id, followed_id=user_id)); following = True
    db.commit(); return {"following": following}


@app.get("/api/v1/me/stats", response_model=StatsOut)
def stats(user: User = Depends(current_user), db: Session = Depends(get_db)):
    followers = db.scalar(select(func.count()).select_from(Follow).where(Follow.followed_id == user.id)) or 0
    following = db.scalar(select(func.count()).select_from(Follow).where(Follow.follower_id == user.id)) or 0
    favorite_count = db.scalar(select(func.count()).select_from(Favorite).where(Favorite.user_id == user.id)) or 0
    stat = db.scalar(select(UserStats).where(UserStats.user_id == user.id))
    return {"followers": followers, "following": following, "minutes_played": stat.minutes_played if stat else 0, "top_genre": stat.top_genre if stat else None, "monthly_top_artist": stat.monthly_top_artist if stat else None, "favorite_count": favorite_count}


@app.get("/api/v1/tracks/{track_id}/comments", response_model=list[CommentOut])
def comments(track_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return list(db.scalars(select(TrackComment).where(TrackComment.track_id == track_id).order_by(TrackComment.created_at.asc())))


@app.post("/api/v1/tracks/{track_id}/comments", response_model=CommentOut, status_code=201)
def add_comment(track_id: int, data: CommentIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not db.get(Track, track_id): raise HTTPException(404, "Track not found")
    comment = TrackComment(user_id=user.id, track_id=track_id, body=data.body.strip()); db.add(comment); db.commit(); db.refresh(comment); return comment


@app.get("/api/v1/tracks/{track_id}/lyrics", response_model=LyricsOut)
def lyrics(track_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    item = db.scalar(select(TrackLyrics).where(TrackLyrics.track_id == track_id))
    if item is None: raise HTTPException(404, "Lyrics not available")
    return item


@app.put("/api/v1/tracks/{track_id}/lyrics", response_model=LyricsOut)
def set_lyrics(track_id: int, payload: LyricsOut, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if payload.track_id != track_id: raise HTTPException(400, "track_id mismatch")
    if not db.get(Track, track_id): raise HTTPException(404, "Track not found")
    item = db.scalar(select(TrackLyrics).where(TrackLyrics.track_id == track_id))
    if item is None: item = TrackLyrics(track_id=track_id, lyrics=payload.lyrics, synced_lyrics_json=payload.synced_lyrics_json); db.add(item)
    else: item.lyrics = payload.lyrics; item.synced_lyrics_json = payload.synced_lyrics_json
    db.commit(); db.refresh(item); return item


@app.get("/api/v1/updates/latest", response_model=UpdateOut | None)
def latest_update(db: Session = Depends(get_db)):
    return db.scalar(select(AppUpdate).order_by(AppUpdate.created_at.desc()).limit(1))


@app.get("/api/v1/tracks/{track_id}/download")
def download(track_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not db.get(Track, track_id): raise HTTPException(404, "Track not found")
    if not settings.downloads_enabled: raise HTTPException(status_code=503, detail="Downloads are temporarily disabled until FlowLy storage is ready")
    raise HTTPException(status_code=501, detail="Download storage is not configured")
