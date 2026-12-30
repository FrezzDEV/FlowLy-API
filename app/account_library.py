"""Private library changes. The Firebase identity determines the only accessible row."""
from time import time

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import JSON, String, delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column
from sqlalchemy.orm.exc import StaleDataError
from .db import Base, get_db
from .public_playlists import Byline, Publication, publisher

router = APIRouter(prefix="/api/v1/me/library", tags=["library"])


class Library(Base):
    __tablename__ = "firebase_libraries"
    uid: Mapped[str] = mapped_column(String(128), primary_key=True)
    revision: Mapped[int] = mapped_column()
    contents: Mapped[dict] = mapped_column(JSON)
    __mapper_args__ = {"version_id_col": revision}


class Track(BaseModel):
    model_config = ConfigDict(extra="forbid", str_max_length=2048)
    title: str = Field(min_length=1)
    artist: str = Field(min_length=1)
    album: str = ""
    duration: int = 0
    deezerId: int | None = None
    videoId: str | None = None
    imageUrl: str | None = None
    artistImageUrl: str | None = None
    deezerArtistId: int | None = None
    deezerAlbumId: int | None = None
    albumTrackCount: int | None = None


class Changes(BaseModel):
    model_config = ConfigDict(extra="forbid")
    favorites: dict[str, Track] = Field(default_factory=dict, max_length=10000)
    removed: list[str] = Field(default_factory=list, max_length=10000)
    artists: list[str] = Field(default_factory=list, max_length=1000)
    unfollowed: list[str] = Field(default_factory=list, max_length=1000)
    clear_recent: bool = False
    recent: dict[str, Track] = Field(default_factory=dict, max_length=20)


RECENT_EPOCH = "X-FlowLy-Recent-Epoch"


@router.post("/sync")
def sync(changes: Changes, response: Response, uid: str = Depends(publisher), db: Session = Depends(get_db),
         recent_epoch: Annotated[int | None, Header(alias=RECENT_EPOCH, ge=0)] = None):
    response.headers["Cache-Control"] = "private, no-store"
    for _ in range(3):
        row = db.get(Library, uid)
        old = row.contents if row else {}
        epoch = old.get("recent_epoch", 0)
        if changes.clear_recent:
            epoch += 1
        elif changes.recent and recent_epoch is not None and recent_epoch != epoch:
            # Do not merge an obsolete snapshot. The phone can retry with just
            # the plays added since its last acknowledgement.
            raise HTTPException(409, "Recent history was cleared",
                                headers={RECENT_EPOCH: str(epoch), "Cache-Control": "private, no-store"})
        response.headers[RECENT_EPOCH] = str(epoch)
        removed = set(changes.removed)
        tracks = {k: v for k, v in old.get("favorites", {}).items() if k not in removed}
        tracks.update({k: v.model_dump(exclude_none=True) for k, v in changes.favorites.items()})
        excluded = {s.casefold() for s in changes.unfollowed}
        artists = {s.casefold(): s for s in old.get("artists", []) if s.casefold() not in excluded}
        artists.update({s.casefold(): s for s in changes.artists})
        recent = {}
        # An explicit clear takes precedence over any bundled stale snapshot.
        incoming = {} if changes.clear_recent else changes.recent
        for k, v in incoming.items():
            recent[k] = v.model_dump(exclude_none=True)
            # Older phones report the whole history on each play. Only the
            # newest item represents the action prompting that upload.
            if epoch and recent_epoch is None:
                break
        saved = {} if changes.clear_recent else old.get("recent", {})
        for k in old.get("recent_order", saved):
            if len(recent) >= 20:
                break
            if k in saved:
                recent.setdefault(k, saved[k])
        result = {"favorites": tracks, "artists": list(artists.values()), "recent": recent}
        if len(tracks) > 10000 or len(artists) > 1000:
            raise HTTPException(422, "Library limit reached")
        # JSON object equality ignores member order. An explicit list makes
        # repeat plays visible to SQLAlchemy and survives key reordering.
        contents = {**result, "recent_order": list(recent), "recent_epoch": epoch}
        if not changes.model_fields_set or old == contents:
            return result
        if not row:
            row = Library(uid=uid)
            db.add(row)
        row.contents = contents
        try:
            db.commit()
            return result
        except (IntegrityError, StaleDataError):
            db.rollback()
    raise HTTPException(409, "Retry sync")


@router.delete("/account-data", status_code=204)
def erase_account_data(request: Request, uid: str = Depends(publisher), db: Session = Depends(get_db)):
    """Purge only the caller's FlowLy data after interactive Firebase reauthentication."""
    signed_in = getattr(request.state, "auth_time", None)
    if type(signed_in) is not int or not -60 <= time() - signed_in <= 300:
        raise HTTPException(403, "Recent sign-in required")
    ids = select(Publication.id).where(Publication.owner == uid)
    db.execute(delete(Byline).where(Byline.publication_id.in_(ids)))
    db.execute(delete(Publication).where(Publication.owner == uid))
    db.execute(delete(Library).where(Library.uid == uid))
    db.commit()
