from datetime import datetime
from sqlalchemy import BigInteger, Boolean, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


class CatalogTrack(Base):
    __tablename__ = "catalog_tracks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    deezer_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    isrc: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(255), index=True)
    artist: Mapped[str] = mapped_column(String(255), index=True)
    album: Mapped[str] = mapped_column(String(255), default="")
    duration_sec: Mapped[int] = mapped_column(Integer, default=0)
    cover_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    yt_video_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    metadata_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class LyricsCache(Base):
    __tablename__ = "lyrics_cache"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    track_id: Mapped[int] = mapped_column(ForeignKey("catalog_tracks.id", ondelete="CASCADE"), unique=True, index=True)
    plain_lyrics: Mapped[str | None] = mapped_column(Text, nullable=True)
    synced_lyrics: Mapped[str | None] = mapped_column(Text, nullable=True)
    not_found: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class RecommendationCache(Base):
    __tablename__ = "recommendations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    track_id: Mapped[int] = mapped_column(ForeignKey("catalog_tracks.id", ondelete="CASCADE"), unique=True, index=True)
    similar_json: Mapped[str] = mapped_column(Text, default="[]")
    tags_json: Mapped[str] = mapped_column(Text, default="[]")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class TrackLabel(Base):
    __tablename__ = "catalog_track_labels"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    catalog_track_id: Mapped[int] = mapped_column(ForeignKey("catalog_tracks.id", ondelete="CASCADE"), index=True)
    label: Mapped[str] = mapped_column(String(40), index=True)
    source: Mapped[str] = mapped_column(String(24), default="title_rule")
    confidence: Mapped[float] = mapped_column(Float, default=0.95)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class TrackAiReport(Base):
    __tablename__ = "catalog_track_ai_reports"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    catalog_track_id: Mapped[int] = mapped_column(ForeignKey("catalog_tracks.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    reason: Mapped[str] = mapped_column(String(32), default="suspected_ai")
    details: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
