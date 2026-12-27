from __future__ import annotations

import re
from typing import Any, Mapping

from PTN import PTN

RESOLUTION_PATTERN = re.compile(r"(?i)(?<!\d)(8k|4k|2160p|1080p|720p|576p|480p)(?!\w)")
EPISODE_PATTERNS = (
    re.compile(r"(?i)[ ._-]*s(\d{1,2})(?:[ ._-]*e(\d{1,3}))?"),
    re.compile(r"(?<![\d])(\d{1,2})x(\d{1,3})(?!\d)"),
)


def _integer(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _quality(value: Any, name: str) -> str | None:
    candidate = str(value).lower() if value else ""
    match = RESOLUTION_PATTERN.search(candidate) or RESOLUTION_PATTERN.search(name)
    if not match:
        return None
    resolution = match.group(1).lower()
    return {"4k": "2160p", "8k": "4320p"}.get(resolution, resolution)


def _fallback_parse(name: str) -> dict[str, Any]:
    title = re.sub(r"\.[A-Za-z0-9]{2,4}$", "", name.strip())
    season = None
    episode = None
    for pattern in EPISODE_PATTERNS:
        match = pattern.search(title)
        if match:
            season = int(match.group(1))
            episode = int(match.group(2)) if match.group(2) else None
            title = title[: match.start()]
            break
    title = re.sub(r"[._]+", " ", title)
    title = re.sub(r"\s+[\-–]\s*[A-Za-z0-9]+$", "", title)
    return {"title": title.strip(" .-_"), "season": season, "episode": episode}


def parse_torrent_name(name: str) -> dict[str, Any]:
    if not name or not name.strip():
        raise ValueError("torrent name must not be empty")
    try:
        parsed = PTN().parse(name)
    except Exception:
        parsed = {}
    fallback = _fallback_parse(name)
    title = str(parsed.get("title") or fallback["title"] or name).strip()
    season = _integer(parsed.get("season"))
    episode = _integer(parsed.get("episode"))
    if season is None:
        season = fallback["season"]
    if episode is None:
        episode = fallback["episode"]
    return {
        "title": title,
        "season": season,
        "episode": episode,
        "quality": _quality(parsed.get("resolution"), name),
        "media_type": "tv" if season is not None or episode is not None else "movie",
        "year": _integer(parsed.get("year")),
        "group": parsed.get("group"),
    }


def _mapping(value: Any) -> dict[str, str]:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return {str(key): str(item) for key, item in value.items()}
    return {str(key): str(item) for key, item in value}


def build_embedding_text(record: Mapping[str, Any]) -> str:
    titles = _mapping(record.get("titles"))
    descriptions = _mapping(record.get("descriptions"))
    lines = []
    for language in ("en", "fr"):
        if titles.get(language):
            lines.append(f"Title ({language}): {titles[language]}")
    if record.get("franchise"):
        lines.append(f"Franchise: {record['franchise']}")
    if record.get("director"):
        lines.append(f"Director: {record['director']}")
    actors = list(record.get("actors") or [])[:5]
    if actors:
        lines.append(f"Actors: {', '.join(actors)}")
    genres = list(record.get("genres") or [])
    if genres:
        lines.append(f"Genres: {', '.join(genres)}")
    for language in ("en", "fr"):
        if descriptions.get(language):
            lines.append(f"Description ({language}): {descriptions[language]}")
    return "\n".join(lines)
