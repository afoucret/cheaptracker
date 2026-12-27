from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from botocore.exceptions import ClientError

LANGUAGES = ("en", "fr", "es", "de")
APPEND_TO_RESPONSE = {
    "movie": (
        "alternative_titles,changes,credits,external_ids,images,keywords,lists,"
        "recommendations,release_dates,reviews,similar,translations,videos"
    ),
    "tv": (
        "aggregate_credits,alternative_titles,changes,content_ratings,credits,"
        "episode_groups,external_ids,images,keywords,lists,recommendations,reviews,"
        "similar,translations,videos"
    ),
}
LANGUAGE_PATTERN = re.compile(r"^[a-z]{2}$")
APPENDAGE_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
CACHE_VERSION = "v2"


def target_languages(value: str | Iterable[str] | None = None) -> tuple[str, ...]:
    raw = value if value is not None else os.environ.get("TARGET_LANGS")
    candidates = raw.split(",") if isinstance(raw, str) else (raw or LANGUAGES)
    languages = tuple(dict.fromkeys(item.strip().lower() for item in candidates if item.strip()))
    if not languages or any(not LANGUAGE_PATTERN.fullmatch(item) for item in languages):
        raise ValueError("TARGET_LANGS must contain comma-separated ISO 639-1 codes")
    return languages


class TMDBError(RuntimeError):
    pass


def _media_type(value: str) -> str:
    if value not in {"movie", "tv"}:
        raise ValueError("media_type must be 'movie' or 'tv'")
    return value


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


def _number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _integer(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _translation_map(details: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    translations = details.get("translations")
    entries = translations.get("translations") if isinstance(translations, Mapping) else None
    if not isinstance(entries, list):
        return {}
    result = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        language = entry.get("iso_639_1")
        data = entry.get("data")
        if isinstance(language, str) and isinstance(data, Mapping):
            result[language] = data
    return result


def _localized_text(
    details: Mapping[str, Any],
    translations: Mapping[str, Mapping[str, Any]],
    language: str,
    media_type: str,
    field: str,
) -> str | None:
    translated = translations.get(language, {})
    if field == "title":
        value = translated.get("title") if media_type == "movie" else translated.get("name")
        value = _text(value) or _text(translated.get("title")) or _text(translated.get("name"))
    else:
        value = _text(translated.get("overview"))
    return value


def extract_media_fields(
    media_type: str,
    details: Mapping[str, Any],
    *,
    languages: str | Iterable[str] | None = None,
) -> dict[str, Any]:
    media_type = _media_type(media_type)
    languages = target_languages(languages)
    translations = _translation_map(details)
    default_title = (
        _text(details.get("title"))
        if media_type == "movie"
        else _text(details.get("name"))
    )
    default_title = (
        default_title
        or _text(details.get("original_title"))
        or _text(details.get("original_name"))
        or _localized_text(details, translations, "en", media_type, "title")
    )
    english_overview = _localized_text(details, translations, "en", media_type, "overview") or _text(
        details.get("overview")
    )
    titles = {}
    descriptions = {}
    for language in languages:
        title = _localized_text(details, translations, language, media_type, "title") or default_title
        overview = _localized_text(
            details,
            translations,
            language,
            media_type,
            "overview",
        ) or english_overview
        if title:
            titles[language] = title
        if overview:
            descriptions[language] = overview
    credits = details.get("credits")
    credits = credits if isinstance(credits, Mapping) else {}
    cast = credits.get("cast")
    actors = []
    if isinstance(cast, list):
        for entry in cast:
            if isinstance(entry, Mapping):
                name = _text(entry.get("name"))
                if name:
                    actors.append(name)
            if len(actors) == 10:
                break
    crew = credits.get("crew")
    crew_director = None
    if isinstance(crew, list):
        for entry in crew:
            if isinstance(entry, Mapping) and entry.get("job") == "Director":
                crew_director = _text(entry.get("name"))
                if crew_director:
                    break
    director = crew_director
    if media_type == "tv":
        creators = details.get("created_by")
        if isinstance(creators, list):
            for creator in creators:
                if isinstance(creator, Mapping):
                    director = _text(creator.get("name"))
                    if director:
                        break
    external_ids = details.get("external_ids")
    external_ids = external_ids if isinstance(external_ids, Mapping) else {}
    imdb_id = _text(external_ids.get("imdb_id")) or _text(details.get("imdb_id"))
    genres_value = details.get("genres")
    genres = []
    if isinstance(genres_value, list):
        genres = [
            name
            for entry in genres_value
            if isinstance(entry, Mapping)
            for name in [_text(entry.get("name"))]
            if name
        ]
    collection = details.get("belongs_to_collection")
    franchise = _text(collection.get("name")) if isinstance(collection, Mapping) else None
    release_date = _text(
        details.get("release_date") if media_type == "movie" else details.get("first_air_date")
    )
    return {
        "imdb_id": imdb_id,
        "titles": titles,
        "descriptions": descriptions,
        "actors": actors,
        "director": director,
        "genres": genres,
        "franchise": franchise,
        "popularity": _number(details.get("popularity")),
        "vote_average": _number(details.get("vote_average")),
        "vote_count": _integer(details.get("vote_count")),
        "release_date": release_date,
    }


def _validated_append_to_response(value: str) -> str:
    items = [item.strip() for item in value.split(",") if item.strip()]
    if (
        not items
        or len(items) > 20
        or any(not APPENDAGE_PATTERN.fullmatch(item) for item in items)
    ):
        raise TMDBError("TMDB append_to_response must contain 1 to 20 valid endpoint names")
    return ",".join(sorted(set(items)))


def _cache_digest(append_to_response: str) -> str:
    return hashlib.sha256(append_to_response.encode("utf-8")).hexdigest()


class TMDBClient:
    def __init__(
        self,
        *,
        read_access_token: str | None = None,
        api_key: str | None = None,
        cache_dir: str | os.PathLike[str] = "cache/tmdb",
        timeout_sec: float = 10.0,
        bucket: str | None = None,
        s3_client: Any | None = None,
        append_to_response: str | None = None,
    ) -> None:
        self.read_access_token = read_access_token or os.environ.get("TMDB_API_READ_ACCESS_TOKEN")
        self.api_key = api_key or os.environ.get("TMDB_API_KEY")
        if not self.read_access_token and not self.api_key:
            raise TMDBError("TMDB_API_READ_ACCESS_TOKEN or TMDB_API_KEY is required")
        self.cache_dir = Path(cache_dir)
        self.timeout_sec = float(timeout_sec)
        self.bucket = bucket or os.environ.get("BUCKET") or os.environ.get("S3_BUCKET")
        self.s3_client = s3_client
        self.append_to_response = append_to_response or os.environ.get("TMDB_APPEND_TO_RESPONSE")
        self._locks: dict[tuple[str, int, str], asyncio.Lock] = {}

    async def _get(self, path: str, params: Mapping[str, Any]) -> Mapping[str, Any]:
        return await asyncio.to_thread(self._get_sync, path, dict(params))

    def _get_sync(self, path: str, params: Mapping[str, Any]) -> Mapping[str, Any]:
        query = dict(params)
        headers = {"Accept": "application/json", "User-Agent": "cheaptracker/1.0"}
        if self.read_access_token:
            headers["Authorization"] = f"Bearer {self.read_access_token}"
        elif self.api_key:
            query["api_key"] = self.api_key
        url = f"https://api.themoviedb.org{path}?{urlencode(query)}"
        request = Request(url, headers=headers, method="GET")
        try:
            with urlopen(request, timeout=self.timeout_sec) as response:
                payload = json.load(response)
        except HTTPError as exc:
            raise TMDBError(f"TMDB returned HTTP {exc.code}") from None
        except (URLError, TimeoutError, json.JSONDecodeError):
            raise TMDBError("TMDB request failed") from None
        if not isinstance(payload, Mapping):
            raise TMDBError("TMDB returned an invalid response")
        return payload

    async def search(
        self,
        title: str,
        media_type: str,
        year: int | None = None,
    ) -> Mapping[str, Any] | None:
        media_type = _media_type(media_type)
        if not title or not title.strip():
            return None
        params: dict[str, Any] = {
            "query": title.strip(),
            "include_adult": "false",
            "language": "en-US",
            "page": 1,
        }
        if year is not None:
            params["year" if media_type == "movie" else "first_air_date_year"] = int(year)
        payload = await self._get(f"/3/search/{media_type}", params)
        results = payload.get("results")
        if not isinstance(results, list):
            return None
        candidates = [entry for entry in results if isinstance(entry, Mapping) and _integer(entry.get("id"), 0) > 0]
        if not candidates:
            return None
        normalized_title = title.strip().casefold()
        for entry in candidates:
            candidate_title = entry.get("title") if media_type == "movie" else entry.get("name")
            if isinstance(candidate_title, str) and candidate_title.strip().casefold() == normalized_title:
                return entry
        return candidates[0]

    async def get_details(self, media_type: str, tmdb_id: int) -> Mapping[str, Any]:
        media_type = _media_type(media_type)
        tmdb_id = int(tmdb_id)
        if tmdb_id <= 0:
            raise ValueError("tmdb_id must be positive")
        append_to_response = _validated_append_to_response(
            self.append_to_response or APPEND_TO_RESPONSE[media_type]
        )
        key = (media_type, tmdb_id, append_to_response)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = await asyncio.to_thread(
                self._read_cache, media_type, tmdb_id, append_to_response
            )
            if cached is not None:
                return cached
            details = await self._get(
                f"/3/{media_type}/{tmdb_id}",
                {"append_to_response": append_to_response},
            )
            await asyncio.to_thread(
                self._write_cache, media_type, tmdb_id, append_to_response, details
            )
            return details

    async def get_media(
        self,
        title: str,
        media_type: str,
        year: int | None = None,
    ) -> tuple[int, Mapping[str, Any]] | None:
        result = await self.search(title, media_type, year)
        if result is None:
            return None
        tmdb_id = _integer(result.get("id"), 0)
        if tmdb_id <= 0:
            return None
        return tmdb_id, await self.get_details(media_type, tmdb_id)

    def _cache_path(self, media_type: str, tmdb_id: int, append_to_response: str) -> Path:
        digest = _cache_digest(append_to_response)
        return self.cache_dir / CACHE_VERSION / digest / f"{media_type}_{int(tmdb_id)}.json"

    def _cache_key(self, media_type: str, tmdb_id: int, append_to_response: str) -> str:
        return self._cache_path(media_type, tmdb_id, append_to_response).as_posix().lstrip("/")

    def _s3(self) -> Any:
        if self.s3_client is None:
            import boto3

            self.s3_client = boto3.client("s3")
        return self.s3_client

    def _read_cache(
        self, media_type: str, tmdb_id: int, append_to_response: str
    ) -> Mapping[str, Any] | None:
        if self.bucket:
            try:
                response = self._s3().get_object(
                    Bucket=self.bucket,
                    Key=self._cache_key(media_type, tmdb_id, append_to_response),
                )
                value = json.loads(response["Body"].read())
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code")
                if code in {"NoSuchKey", "404", "NotFound"}:
                    return None
                raise
            except (json.JSONDecodeError, UnicodeDecodeError):
                return None
        else:
            try:
                with self._cache_path(media_type, tmdb_id, append_to_response).open(
                    "r", encoding="utf-8"
                ) as handle:
                    value = json.load(handle)
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                return None
        return value if isinstance(value, Mapping) else None

    def _write_cache(
        self,
        media_type: str,
        tmdb_id: int,
        append_to_response: str,
        details: Mapping[str, Any],
    ) -> None:
        serialized = json.dumps(details, ensure_ascii=False, separators=(",", ":"))
        if self.bucket:
            self._s3().put_object(
                Bucket=self.bucket,
                Key=self._cache_key(media_type, tmdb_id, append_to_response),
                Body=serialized.encode("utf-8"),
                ContentType="application/json",
            )
            return
        destination = self._cache_path(media_type, tmdb_id, append_to_response)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary_name = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=destination.parent,
                prefix=destination.name + ".",
                suffix=".tmp",
                delete=False,
            ) as handle:
                temporary_name = handle.name
                handle.write(serialized)
            os.replace(temporary_name, destination)
        finally:
            if temporary_name is not None and os.path.exists(temporary_name):
                os.unlink(temporary_name)
