"""Rank device search results without collecting credentials or stream URLs."""
import re
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

router = APIRouter()

# NewPipe results are public page slugs. Never accept arbitrary URLs as IDs.
_IDS = {
    "soundcloud": re.compile(r"[\w-]+/[\w-]+", re.ASCII),
    "bandcamp": re.compile(r"[a-z0-9-]+/track/[\w-]+", re.ASCII),
    "vk": re.compile(r"-?[0-9]+_[0-9]+"),
    "yandex": re.compile(r"[0-9]+"),
}


class Recording(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=300)
    artist: str = Field(min_length=1, max_length=300)
    duration_sec: int = Field(ge=0, le=86400)


class Candidate(Recording):
    provider_id: str = Field(min_length=1, max_length=300)


class StreamMatch(Recording):
    provider: Literal["soundcloud", "bandcamp", "vk", "yandex"]
    candidates: list[Candidate] = Field(max_length=20)


def _normalize(value: str) -> str:
    return re.sub(r"[\W_]+", " ", value.casefold()).strip()


def _artist(value: str) -> str:
    return _normalize(re.split(r",|\s+(?:feat|ft)\.?\s+", value, 1, flags=re.I)[0])


def _title(value: str, artist: str) -> str:
    value = re.sub(r"[\[(](?:official (?:audio|video)|lyrics?)[\])]", "", value, flags=re.I)
    value = re.split(r"\s*[\[(]?(?:feat\.|ft\.)\s+", value, 1, flags=re.I)[0]
    parts = re.split(r"\s+[-–—]\s+", value, maxsplit=1)
    if len(parts) == 2 and _normalize(parts[0]) == artist:
        value = parts[1]
    return _normalize(value)


@router.post("/stream/match")
def match_stream(request: StreamMatch):
    """Return only IDs the phone can resolve with the listener's own access."""
    artist = _artist(request.artist)
    title = _title(request.title, artist)
    ranked: list[tuple[int, str]] = []
    for row in request.candidates:
        if not _IDS[request.provider].fullmatch(row.provider_id):
            continue
        if not artist or not title or _artist(row.artist) != artist or _title(row.title, artist) != title:
            continue
        # Bandcamp search omits duration. The device checks it when opening the track.
        if not row.duration_sec and request.provider != "bandcamp":
            continue
        delta = abs(row.duration_sec - request.duration_sec)
        if row.duration_sec and request.duration_sec and delta > 5:
            continue
        if row.duration_sec == 30 and request.duration_sec != 30:
            continue
        ranked.append((delta if row.duration_sec else 86401, row.provider_id))
    ranked.sort(key=lambda pair: pair[0])
    ids = list(dict.fromkeys(key for _, key in ranked))
    return {"provider": request.provider, "ids": ids[:3]}
