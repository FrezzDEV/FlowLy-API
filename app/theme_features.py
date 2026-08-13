from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from .db import Base, get_db
from .auth import current_user
from .models import Track, User


class ThemePreset(Base):
    __tablename__ = "theme_presets"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    config_json: Mapped[str] = mapped_column(Text, default="{}")
    cover_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_public: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    downloads: Mapped[int] = mapped_column(Integer, default=0)
    rating_sum: Mapped[int] = mapped_column(Integer, default=0)
    rating_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ThemeRating(Base):
    __tablename__ = "theme_ratings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    theme_id: Mapped[int] = mapped_column(ForeignKey("theme_presets.id", ondelete="CASCADE"), index=True)
    rating: Mapped[int] = mapped_column(Integer)
    __table_args__ = (UniqueConstraint("user_id", "theme_id", name="uq_theme_rating"),)


class ThemeComment(Base):
    __tablename__ = "theme_comments"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    theme_id: Mapped[int] = mapped_column(ForeignKey("theme_presets.id", ondelete="CASCADE"), index=True)
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ImportJob(Base):
    __tablename__ = "import_jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    source: Mapped[str] = mapped_column(String(32))
    source_url: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32), default="queued")
    result_json: Mapped[str] = mapped_column(Text, default="[]")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ThemeIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    config: dict[str, Any] = Field(default_factory=dict)
    cover_url: str | None = None
    is_public: bool = False


class ThemeOut(ThemeIn):
    id: int
    user_id: int
    downloads: int
    rating: float
    created_at: datetime


class RatingIn(BaseModel):
    rating: int = Field(ge=1, le=5)


class CommentIn(BaseModel):
    body: str = Field(min_length=1, max_length=2000)


class ImportIn(BaseModel):
    source: str = Field(pattern=r"^(spotify|youtube_music|apple_music|deezer|generic)$")
    source_url: str = Field(min_length=1, max_length=2000)


class ImportOut(BaseModel):
    id: int
    source: str
    source_url: str
    status: str
    error: str | None
    result: list[dict[str, Any]]
    created_at: datetime


router = APIRouter(prefix="/api/v1")


def _theme_out(item: ThemePreset) -> ThemeOut:
    import json
    return ThemeOut(id=item.id, user_id=item.user_id, name=item.name, config=json.loads(item.config_json or "{}"), cover_url=item.cover_url, is_public=item.is_public, downloads=item.downloads, rating=(item.rating_sum / item.rating_count if item.rating_count else 0), created_at=item.created_at)


@router.get("/me/themes", response_model=list[ThemeOut])
def my_themes(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return [_theme_out(x) for x in db.scalars(select(ThemePreset).where(ThemePreset.user_id == user.id).order_by(ThemePreset.created_at.desc())).all()]


@router.post("/me/themes", response_model=ThemeOut, status_code=201)
def create_theme(data: ThemeIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    import json
    item = ThemePreset(user_id=user.id, name=data.name, config_json=json.dumps(data.config), cover_url=data.cover_url, is_public=data.is_public)
    db.add(item); db.commit(); db.refresh(item)
    return _theme_out(item)


@router.get("/themes/popular", response_model=list[ThemeOut])
def popular_themes(db: Session = Depends(get_db)):
    items = db.scalars(select(ThemePreset).where(ThemePreset.is_public.is_(True)).order_by(ThemePreset.downloads.desc(), ThemePreset.rating_sum.desc()).limit(50)).all()
    return [_theme_out(x) for x in items]


@router.post("/themes/{theme_id}/download", response_model=ThemeOut)
def download_theme(theme_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    item = db.get(ThemePreset, theme_id)
    if not item or not item.is_public: raise HTTPException(404, "Theme not found")
    item.downloads += 1; db.commit(); db.refresh(item)
    return _theme_out(item)


@router.post("/themes/{theme_id}/rating", response_model=ThemeOut)
def rate_theme(theme_id: int, data: RatingIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    item = db.get(ThemePreset, theme_id)
    if not item or not item.is_public: raise HTTPException(404, "Theme not found")
    old = db.scalar(select(ThemeRating).where(ThemeRating.user_id == user.id, ThemeRating.theme_id == theme_id))
    if old:
        item.rating_sum += data.rating - old.rating; old.rating = data.rating
    else:
        db.add(ThemeRating(user_id=user.id, theme_id=theme_id, rating=data.rating)); item.rating_sum += data.rating; item.rating_count += 1
    db.commit(); db.refresh(item)
    return _theme_out(item)


@router.post("/themes/{theme_id}/comments")
def comment_theme(theme_id: int, data: CommentIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not db.get(ThemePreset, theme_id): raise HTTPException(404, "Theme not found")
    comment = ThemeComment(user_id=user.id, theme_id=theme_id, body=data.body.strip())
    db.add(comment); db.commit(); db.refresh(comment)
    return {"id": comment.id, "user_id": comment.user_id, "theme_id": comment.theme_id, "body": comment.body, "created_at": comment.created_at}


@router.post("/imports", response_model=ImportOut, status_code=202)
def create_import(data: ImportIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    job = ImportJob(user_id=user.id, source=data.source, source_url=data.source_url, status="queued")
    db.add(job); db.commit(); db.refresh(job)
    return ImportOut(id=job.id, source=job.source, source_url=job.source_url, status=job.status, error=job.error, result=[], created_at=job.created_at)


@router.get("/imports/{job_id}", response_model=ImportOut)
def get_import(job_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    import json
    job = db.get(ImportJob, job_id)
    if not job or job.user_id != user.id: raise HTTPException(404, "Import job not found")
    return ImportOut(id=job.id, source=job.source, source_url=job.source_url, status=job.status, error=job.error, result=json.loads(job.result_json or "[]"), created_at=job.created_at)
