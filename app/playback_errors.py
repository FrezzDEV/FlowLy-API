"""Untrusted device diagnostics for Render. No raw exceptions, IDs or URLs."""
import json
import logging
import re
from datetime import timezone
from typing import Literal

from fastapi import APIRouter, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

router = APIRouter()
_logger = logging.getLogger("flowly.playback")
_sensitive = re.compile(
    r"(?:[a-z][a-z0-9+.\-]*://|www\.|\b(?:bearer|oauth)\s+|(?:token|signature|api_key)\s*="
    r"|[A-Za-z0-9_-]{40,}|[\x00-\x1f\x7f-\x9f\u2028\u2029])", re.I,
)


class PlaybackError(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    occurred_at: AwareDatetime
    version: str = Field(max_length=40, pattern=r"^[0-9][0-9A-Za-z.+_-]*$")
    provider: Literal["youtube_music", "audius", "soundcloud", "bandcamp", "vk", "yandex", "auto"]
    stage: Literal["search", "resolve", "open", "play", "refresh", "download"]
    artist: str = Field(min_length=1, max_length=160)
    title: str = Field(min_length=1, max_length=160)
    reason: Literal["http", "dns", "tls", "timeout", "network", "player", "unavailable",
                    "no_match", "resolver", "duration_mismatch", "invalid_audio", "unknown"]
    http_status: int | None = Field(default=None, ge=400, le=599)
    player_code: int | None = Field(default=None, ge=-2147483648, le=2147483647)
    exo_code: int | None = Field(default=None, ge=0, le=2147483647)
    exo_name: str | None = Field(default=None, max_length=90, pattern=r"^ERROR_CODE_[A-Z0-9_]+$")

    @field_validator("title", "artist")
    @classmethod
    def safe_metadata(cls, value: str) -> str:
        return "[redacted]" if _sensitive.search(value) else value


@router.post("/playback/errors", status_code=204)
async def report_playback_error(event: PlaybackError) -> Response:
    fields = event.model_dump(exclude_none=True)
    fields["occurred_at"] = event.occurred_at.astimezone(timezone.utc).isoformat()
    _logger.warning("playback_error %s", json.dumps(fields, ensure_ascii=False, separators=(",", ":")))
    return Response(status_code=204)
