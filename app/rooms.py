"""Listening rooms: one host plays, members follow and suggest tracks.

The host's phone owns the real queue and publishes what it plays. Members poll
the snapshot and send their tracks to the inbox, which the host empties.
"""
import json
import secrets
import re
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from .auth import current_user
from .db import Base, get_db
from .models import User

router = APIRouter(prefix="/api/v1/rooms", tags=["listening rooms"])

CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 6
MAX_MEMBERS = 20
MAX_INBOX = 50
MAX_UPCOMING = 30
MAX_TRACK_BYTES = 4000
ROOM_LIFETIME = timedelta(hours=12)
MEMBER_TIMEOUT = timedelta(seconds=30)


class Room(Base):
    __tablename__ = "listening_rooms"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(8), unique=True, index=True)
    host_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    track_json: Mapped[str] = mapped_column(Text, default="")
    upcoming_json: Mapped[str] = mapped_column(Text, default="[]")
    position_ms: Mapped[int] = mapped_column(BigInteger, default=0)
    playing: Mapped[bool] = mapped_column(Boolean, default=False)
    state_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    active_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class RoomMember(Base):
    __tablename__ = "listening_room_members"
    __table_args__ = (UniqueConstraint("room_id", "user_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    room_id: Mapped[int] = mapped_column(ForeignKey("listening_rooms.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(40))
    avatar: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    seen_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class RoomRequest(Base):
    __tablename__ = "listening_room_requests"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    room_id: Mapped[int] = mapped_column(ForeignKey("listening_rooms.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(40))
    track_json: Mapped[str] = mapped_column(Text)


def _checked_track(track: dict) -> dict:
    if not str(track.get("title") or "").strip() or not str(track.get("artist") or "").strip():
        raise ValueError("A track needs a title and an artist")
    if len(json.dumps(track, ensure_ascii=False).encode()) > MAX_TRACK_BYTES:
        raise ValueError("Track is too large")
    return track


class MemberIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)

    avatar: str | None = Field(default=None, max_length=2048)

    @field_validator("avatar")
    @classmethod
    def profile_photo(cls, value: str | None) -> str | None:
        # Room participants should never be directed to arbitrary hosts.
        if value and re.fullmatch(r"https://lh[0-9]+[.]googleusercontent[.]com/[^\\\s]+", value):
            return value
        return None

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Name is empty")
        return value


class TrackIn(BaseModel):
    track: dict

    _check = field_validator("track")(classmethod(lambda cls, value: _checked_track(value)))


class StateIn(BaseModel):
    track: dict | None = None
    upcoming: list[dict] = Field(default_factory=list, max_length=MAX_UPCOMING)
    position_ms: int = Field(default=0, ge=0, le=86_400_000)
    playing: bool = False
    accepted: list[int] = Field(default_factory=list, max_length=MAX_INBOX)

    @field_validator("track")
    @classmethod
    def check_track(cls, value):
        return None if value is None else _checked_track(value)

    @field_validator("upcoming")
    @classmethod
    def check_upcoming(cls, value):
        return [_checked_track(item) for item in value]


def _room(code: str, db: Session, *, reserve: bool = False) -> Room:
    key = Room.code == code.strip().upper()
    query = select(Room).where(key)
    if reserve:
        # Capacity check and insertion must share a lock until commit.
        if db.get_bind().dialect.name == "sqlite":
            db.execute(update(Room).where(key).values(active_at=Room.active_at))
        else:
            query = query.with_for_update()
    room = db.scalar(query)
    if room is None or datetime.utcnow() - room.active_at > ROOM_LIFETIME:
        raise HTTPException(404, "Room not found")
    return room


def _member(room: Room, user: User, db: Session) -> RoomMember:
    member = db.scalar(select(RoomMember).where(RoomMember.room_id == room.id, RoomMember.user_id == user.id))
    if member is None:
        raise HTTPException(403, "Join the room first")
    return member


def _snapshot(room: Room, user: User, db: Session) -> dict:
    now = datetime.utcnow()
    members = db.scalars(select(RoomMember).where(RoomMember.room_id == room.id).order_by(RoomMember.id)).all()
    is_host = room.host_id == user.id
    requests = []
    if is_host:
        rows = db.scalars(select(RoomRequest).where(RoomRequest.room_id == room.id).order_by(RoomRequest.id)).all()
        requests = [{"id": row.id, "by": row.name, "track": json.loads(row.track_json)} for row in rows]
    track = json.loads(room.track_json) if room.track_json else None
    age = max(0, int((now - room.state_at).total_seconds() * 1000))
    position = room.position_ms
    playing = room.playing and track is not None
    live = now - room.active_at <= MEMBER_TIMEOUT
    if playing and not live:
        # Freeze at a bounded position until the host publishes again.
        position += min(age, int(MEMBER_TIMEOUT.total_seconds() * 1000))
        playing = False
    duration = (track or {}).get("duration")
    if type(duration) is int and duration > 0 and position + (age if playing else 0) >= duration * 1000:
        position, playing = duration * 1000, False
    return {
        "code": room.code,
        "is_host": is_host,
        "host_online": live,
        "members": [
            {"name": item.name, "host": item.user_id == room.host_id,
             "self": item.user_id == user.id, "avatar": item.avatar}
            for item in members
            if now - item.seen_at <= MEMBER_TIMEOUT or item.user_id == room.host_id
        ],
        "track": track,
        "upcoming": json.loads(room.upcoming_json),
        "position_ms": position,
        "playing": playing,
        # Age is computed here, so phones with wrong clocks still line up.
        "age_ms": age,
        "requests": requests,
    }


def _delete_room(room: Room, db: Session) -> None:
    db.execute(delete(RoomRequest).where(RoomRequest.room_id == room.id))
    db.execute(delete(RoomMember).where(RoomMember.room_id == room.id))
    db.delete(room)


@router.post("", status_code=201)
def create_room(data: MemberIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    stale = datetime.utcnow() - ROOM_LIFETIME
    for room in db.scalars(select(Room).where((Room.active_at < stale) | (Room.host_id == user.id))).all():
        _delete_room(room, db)
    db.flush()
    for _ in range(5):
        room = Room(code="".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH)), host_id=user.id)
        db.add(room)
        try:
            db.flush()
            break
        except IntegrityError:
            db.rollback()
    else:
        raise HTTPException(503, "Could not create a room")
    db.add(RoomMember(room_id=room.id, user_id=user.id, name=data.name, avatar=data.avatar))
    db.commit()
    return _snapshot(room, user, db)


@router.post("/{code}/join")
def join_room(code: str, data: MemberIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    room = _room(code, db, reserve=True)
    member = db.scalar(select(RoomMember).where(RoomMember.room_id == room.id, RoomMember.user_id == user.id))
    if member is None:
        db.execute(delete(RoomMember).where(
            RoomMember.room_id == room.id,
            RoomMember.user_id != room.host_id,
            RoomMember.seen_at < datetime.utcnow() - MEMBER_TIMEOUT,
        ))
        count = db.scalar(select(func.count()).select_from(RoomMember).where(RoomMember.room_id == room.id))
        if count >= MAX_MEMBERS:
            raise HTTPException(409, "Room is full")
        db.add(RoomMember(room_id=room.id, user_id=user.id, name=data.name, avatar=data.avatar))
    else:
        member.name = data.name
        member.avatar = data.avatar
        member.seen_at = datetime.utcnow()
    db.commit()
    return _snapshot(room, user, db)


@router.get("/{code}")
def read_room(code: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    room = _room(code, db)
    _member(room, user, db).seen_at = datetime.utcnow()
    db.commit()
    return _snapshot(room, user, db)


@router.put("/{code}/state")
def publish_state(code: str, data: StateIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    room = _room(code, db)
    if room.host_id != user.id:
        raise HTTPException(403, "Only the host controls playback")
    now = datetime.utcnow()
    _member(room, user, db).seen_at = now
    room.track_json = "" if data.track is None else json.dumps(data.track, ensure_ascii=False)
    room.upcoming_json = json.dumps(data.upcoming, ensure_ascii=False)
    room.position_ms = data.position_ms
    room.playing = data.playing
    room.state_at = room.active_at = now
    if data.accepted:
        db.execute(delete(RoomRequest).where(RoomRequest.room_id == room.id, RoomRequest.id.in_(data.accepted)))
    db.commit()
    return _snapshot(room, user, db)


@router.post("/{code}/requests", status_code=201)
def request_track(code: str, data: TrackIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    room = _room(code, db, reserve=True)
    member = _member(room, user, db)
    count = db.scalar(select(func.count()).select_from(RoomRequest).where(RoomRequest.room_id == room.id))
    if count >= MAX_INBOX:
        raise HTTPException(409, "The queue is full")
    db.add(RoomRequest(room_id=room.id, name=member.name, track_json=json.dumps(data.track, ensure_ascii=False)))
    db.commit()
    return {"accepted": True}


@router.post("/{code}/leave")
def leave_room(code: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    room = _room(code, db)
    if room.host_id == user.id:
        _delete_room(room, db)
    else:
        db.execute(delete(RoomMember).where(RoomMember.room_id == room.id, RoomMember.user_id == user.id))
    db.commit()
    return {"left": True}
