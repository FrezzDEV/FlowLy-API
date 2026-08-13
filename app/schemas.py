from datetime import datetime
from pydantic import BaseModel, ConfigDict, EmailStr, Field


class UserCreate(BaseModel):
    email: EmailStr
    username: str = Field(min_length=2, max_length=32, pattern=r"^[A-Za-z0-9_.-]+$")
    password: str = Field(min_length=8, max_length=128)


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    email: EmailStr
    username: str
    avatar_url: str | None
    language: str
    download_directory: str | None


class ProfileUpdate(BaseModel):
    username: str | None = Field(default=None, min_length=2, max_length=32, pattern=r"^[A-Za-z0-9_.-]+$")
    avatar_url: str | None = None
    language: str | None = Field(default=None, pattern=r"^(en|ru)$")
    download_directory: str | None = Field(default=None, max_length=1000)


class FilterSettingsIn(BaseModel):
    hide_remixes: bool = False
    hide_covers: bool = False
    hide_parodies: bool = False
    hide_ai: bool = False
    originals_first: bool = True
    hide_duplicates: bool = True
    allow_studio: bool = True
    allow_live: bool = True
    allow_acoustic: bool = True
    allow_clean: bool = True


class FilterSettingsOut(FilterSettingsIn):
    model_config = ConfigDict(from_attributes=True)
    id: int
    user_id: int


class TrackCreate(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    artist: str = Field(min_length=1, max_length=255)
    artwork_url: str | None = None
    audio_url: str | None = None
    duration_seconds: int | None = Field(default=None, ge=0)


class TrackOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    title: str
    artist: str
    artwork_url: str | None
    audio_url: str | None
    duration_seconds: int | None


class TrackMetadataIn(BaseModel):
    version_type: str = Field(pattern=r"^(original|remix|cover|parody|live|acoustic|clean)$")
    is_ai_generated: bool = False
    canonical_id: str | None = None


class CommentIn(BaseModel):
    body: str = Field(min_length=1, max_length=2000)


class CommentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    user_id: int
    track_id: int
    body: str
    created_at: datetime


class LyricsOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    track_id: int
    lyrics: str
    synced_lyrics_json: str | None


class FollowOut(BaseModel):
    following: bool


class StatsOut(BaseModel):
    followers: int
    following: int
    minutes_played: int
    top_genre: str | None
    monthly_top_artist: str | None
    favorite_count: int


class UpdateOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    version: str
    notes: str
    apk_url: str | None
    is_required: bool
