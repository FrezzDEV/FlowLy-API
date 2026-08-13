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


class UpdateOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    version: str
    notes: str
    apk_url: str | None
    is_required: bool
