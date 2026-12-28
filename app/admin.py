"""Read-only statistics for FlowLy Control, the admin phone app
(repository FrezzDEV/FlowLy-Control). The listener app does not use it.

The path is /api/v2/admin although this service is otherwise /api/v1: it is the
contract the admin app already calls, shared with FlowLy-API-v2.

Protected by ADMIN_TOKEN (at least 32 characters, set in the Render
environment). Without it the routes answer 503. Never add writes here, and never
return emails, password hashes, device secrets or Firebase UIDs.

Signed-in Firebase accounts have no row in `users`; they are counted from their
synced library and public playlists. Those tables keep no creation date or name,
so registrations by day and the account list cover only local `users`.
All timestamps and day boundaries are UTC.
"""
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .account_library import Library
from .config import settings
from .db import get_db
from .models import AnonymousDevice, User, UserEvent
from .music_models import CatalogTrack, TrackAiReport
from .public_playlists import Publication
from .rooms import Room, RoomMember

ONLINE_WINDOW = timedelta(minutes=5)
LISTEN_EVENTS = ("play", "complete", "skip", "repeat")
bearer = HTTPBearer(auto_error=False)


def require_admin(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
    if len(settings.admin_token) < 32:
        raise HTTPException(503, "Admin API is not configured")
    if credentials is None or not secrets.compare_digest(
            credentials.credentials.encode(), settings.admin_token.encode()):
        raise HTTPException(401, "Invalid admin token")


router = APIRouter(prefix="/api/v2/admin", tags=["admin"], dependencies=[Depends(require_admin)])


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat() + "Z"


def _is_guest():
    return User.id.in_(select(AnonymousDevice.user_id))


@router.get("/stats")
def stats(db: Session = Depends(get_db)):
    now = _now()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    online_since = now - ONLINE_WINDOW
    first_day = today - timedelta(days=29)

    def count(query) -> int:
        return db.scalar(query) or 0

    accounts = select(func.count(User.id)).where(~_is_guest())
    firebase = count(select(func.count()).select_from(
        select(Library.uid).union(select(Publication.owner)).subquery()))
    active = select(func.count(func.distinct(UserEvent.user_id)))
    listens = (UserEvent.event_type.in_(LISTEN_EVENTS), UserEvent.created_at >= today)
    listened_ms = count(select(func.sum(UserEvent.played_ms)).where(*listens))
    listeners = count(active.where(*listens))

    # Grouped in Python: date functions differ between SQLite and PostgreSQL.
    days = [(first_day + timedelta(days=i)).date() for i in range(30)]
    registrations = dict.fromkeys(days, 0)
    for (created,) in db.execute(select(User.created_at).where(User.created_at >= first_day, ~_is_guest())):
        if created.date() in registrations:
            registrations[created.date()] += 1
    daily: dict = {day: set() for day in days}
    rows = db.execute(select(UserEvent.user_id, UserEvent.created_at)
                      .where(UserEvent.created_at >= first_day)
                      .execution_options(yield_per=1000))
    for user_id, created in rows:
        if created.date() in daily:
            daily[created.date()].add(user_id)

    reports = db.execute(
        select(TrackAiReport.id, CatalogTrack.title, CatalogTrack.artist, TrackAiReport.reason,
               TrackAiReport.status, TrackAiReport.created_at)
        .join(CatalogTrack, CatalogTrack.id == TrackAiReport.catalog_track_id)
        .order_by(TrackAiReport.created_at.desc()).limit(50)
    ).all()

    return {
        "generated_at": _iso(now),
        "accounts": count(accounts) + firebase,
        "accounts_today": count(accounts.where(User.created_at >= today)),
        "verified": firebase,
        "guests": count(select(func.count(AnonymousDevice.id))),
        "online": count(active.where(UserEvent.created_at >= online_since)),
        "active_today": count(active.where(UserEvent.created_at >= today)),
        "active_yesterday": count(active.where(
            UserEvent.created_at >= today - timedelta(days=1), UserEvent.created_at < today)),
        "plays_today": count(select(func.count(UserEvent.id)).where(
            UserEvent.event_type == "play", UserEvent.created_at >= today)),
        "avg_listen_minutes": round(listened_ms / listeners / 60000) if listeners else 0,
        "rooms_active": count(select(func.count(func.distinct(Room.id)))
                              .join(RoomMember, RoomMember.room_id == Room.id)
                              .where(RoomMember.seen_at >= online_since)),
        "days": [{"date": day.isoformat(), "registrations": registrations[day], "active": len(daily[day])}
                 for day in days],
        "reports_pending": count(select(func.count(TrackAiReport.id)).where(TrackAiReport.status == "pending")),
        "reports": [{"id": r.id, "title": r.title, "artist": r.artist, "reason": r.reason,
                     "status": r.status, "created_at": _iso(r.created_at)} for r in reports],
    }


@router.get("/accounts")
def accounts(limit: int = 100, db: Session = Depends(get_db)):
    limit = max(1, min(limit, 500))
    last_event = (select(UserEvent.user_id, func.max(UserEvent.created_at).label("at"))
                  .group_by(UserEvent.user_id).subquery())
    rows = db.execute(
        select(User.id, User.username, User.created_at, last_event.c.at)
        .outerjoin(last_event, last_event.c.user_id == User.id)
        .where(~_is_guest())
        .order_by(User.created_at.desc()).limit(limit)
    ).all()
    now = _now()
    return {"data": [{
        "id": r.id,
        "username": r.username,
        "created_at": _iso(r.created_at),
        "last_seen_at": _iso(r.at),
        "online": r.at is not None and r.at >= now - ONLINE_WINDOW,
        "verified": False,
    } for r in rows]}
