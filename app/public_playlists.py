"""Public snapshots. Firebase identities remain private to their owners."""
import base64
import binascii
import json
import re
import uuid
import zlib
from datetime import datetime, timezone

import requests
from cachecontrol import CacheControl
from google.auth import exceptions
from google.auth.transport.requests import Request
from google.oauth2 import id_token
from fastapi import APIRouter, Depends, HTTPException, Request as ApiRequest
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import DateTime, String, Text, UniqueConstraint, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from .db import Base, get_db

router = APIRouter(prefix="/api/v1/public-playlists", tags=["public playlists"])
PROJECT = "flowly-751a7"
certificates = Request(session=CacheControl(requests.Session()))
bearer = HTTPBearer(auto_error=False)


def publisher(request: ApiRequest, credentials: HTTPAuthorizationCredentials | None = Depends(bearer)) -> str:
    if credentials is None:
        raise HTTPException(401, "Sign in to publish")
    try:
        claims = id_token.verify_firebase_token(credentials.credentials, certificates, audience=PROJECT)
    except ValueError as exc:
        raise HTTPException(401, "Invalid Firebase identity") from exc
    except exceptions.TransportError as exc:
        raise HTTPException(503, "Identity service unavailable") from exc
    if claims.get("iss") != f"https://securetoken.google.com/{PROJECT}" or not claims.get("sub"):
        raise HTTPException(401, "Invalid Firebase identity")
    if claims.get("firebase", {}).get("sign_in_provider") not in ("password", "google.com", "apple.com"):
        raise HTTPException(403, "Account required")
    name = " ".join(str(claims.get("name") or "").split())
    request.state.auth_time = claims.get("auth_time")
    request.state.author = name[:64] if name and "@" not in name else ""
    return claims["sub"]


class Publication(Base):
    __tablename__ = "public_playlists"
    __table_args__ = (UniqueConstraint("owner", "local_id"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: uuid.uuid4().hex)
    owner: Mapped[str] = mapped_column(String(128))
    local_id: Mapped[str] = mapped_column(String(100))
    title: Mapped[str] = mapped_column(String(512))
    count: Mapped[int]
    cover: Mapped[str | None] = mapped_column(String(32))
    payload: Mapped[str] = mapped_column(Text)
    updated: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class Byline(Base):
    __tablename__ = "public_playlist_bylines"
    publication_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(64))


class Snapshot(BaseModel):
    show_author: bool = False
    payload: str = Field(min_length=1, max_length=32768, pattern="^[a-zA-Z0-9_-]+$")


def validate(payload: str):
    def label(value):
        return isinstance(value, str) and 0 < len(value.strip()) <= len(value) <= 512

    try:
        decoder = zlib.decompressobj()
        raw = decoder.decompress(base64.urlsafe_b64decode(payload + "==="), 262145)
        if not decoder.eof or decoder.unused_data or len(raw) > 262144:
            raise ValueError
        data = json.loads(raw.decode("utf8"))
        if not isinstance(data, list) or len(data) != 3 or data[0] != 1 or not label(data[1]):
            raise ValueError
        rows = data[2]
        if not isinstance(rows, list) or not 1 <= len(rows) <= 500:
            raise ValueError
        for row in rows:
            if not isinstance(row, list) or len(row) != 6:
                raise ValueError
            title, artist, seconds, catalog, video, cover = row
            if not label(title) or not label(artist) or type(seconds) is not int or not 0 <= seconds <= 86400:
                raise ValueError
            if catalog is not None and (type(catalog) is not int or not 0 < catalog < 2**63):
                raise ValueError
            if video is not None and not re.fullmatch("[a-zA-Z0-9_-]{11}", video):
                raise ValueError
            if cover is not None and not re.fullmatch("[a-fA-F0-9]{32}", cover):
                raise ValueError
            if video is None and catalog is None:
                raise ValueError
        return data[1].strip(), len(rows), next((r[5] for r in rows if r[5]), None)
    except (ValueError, TypeError, RecursionError, binascii.Error, zlib.error) as exc:
        raise HTTPException(422, "Invalid playlist") from exc


def summary(item: Publication, author: str | None):
    label = author or f"Слушатель {item.id[:5].upper()}"
    return {"author": label, "id": item.id, "title": item.title, "count": item.count, "cover": item.cover}


@router.get("")
def latest(db: Session = Depends(get_db)):
    rows = select(Publication, Byline.name).outerjoin(Byline, Byline.publication_id == Publication.id)
    return [summary(p, name) for p, name in db.execute(rows.order_by(Publication.updated.desc()).limit(30))]


@router.get("/{public_id}")
def read(public_id: str, db: Session = Depends(get_db)):
    item = db.get(Publication, public_id)
    if not item:
        raise HTTPException(404, "Playlist no longer published")
    byline = db.get(Byline, public_id)
    return {**summary(item, byline.name if byline else None), "payload": item.payload}


def owned(db, uid, local_id):
    return db.scalar(select(Publication).filter_by(owner=uid, local_id=local_id))


@router.put("/mine/{local_id}")
def publish(request: ApiRequest, local_id: str, body: Snapshot, uid: str = Depends(publisher), db: Session = Depends(get_db)):
    if not re.fullmatch("[a-zA-Z0-9_-]{1,100}", local_id):
        raise HTTPException(422, "Invalid playlist id")
    title, count, cover = validate(body.payload)
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    values = dict(title=title, count=count, cover=cover, payload=body.payload, updated=datetime.now(timezone.utc))
    # Concurrent first publications must return the same permanent link.
    query = insert(Publication).values(owner=uid, local_id=local_id, **values)
    db.execute(query.on_conflict_do_update(
        index_elements=[Publication.owner, Publication.local_id], set_=values,
    ))
    item = db.scalar(select(Publication).filter_by(owner=uid, local_id=local_id)
                     .execution_options(populate_existing=True))
    name = getattr(request.state, "author", "") if body.show_author else ""
    db.execute(insert(Byline).values(publication_id=item.id, name=name).on_conflict_do_update(
        index_elements=[Byline.publication_id], set_={"name": name},
    ))
    result = summary(item, name)
    db.commit()
    return result


@router.delete("/mine/{local_id}", status_code=204)
def remove(local_id: str, uid: str = Depends(publisher), db: Session = Depends(get_db)):
    item = owned(db, uid, local_id)
    if item:
        byline = db.get(Byline, item.id)
        if byline:
            db.delete(byline)
        db.delete(item)
        db.commit()


@router.get("/mine/list")
def my_publications(uid: str = Depends(publisher), db: Session = Depends(get_db)):
    query = select(Publication, Byline.name).outerjoin(Byline, Byline.publication_id == Publication.id)
    query = query.where(Publication.owner == uid).order_by(Publication.updated.desc())
    return [{**summary(p, name), "local_id": p.local_id} for p, name in db.execute(query)]
