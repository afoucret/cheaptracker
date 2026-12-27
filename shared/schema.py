from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any, Iterable, Mapping

import pyarrow as pa
import pyarrow.parquet as pq

EMBEDDING_DIMENSIONS = 256
INFOHASH_PATTERN = re.compile(r"^[0-9a-f]{40}$")

TORRENT_SCHEMA = pa.struct(
    [
        pa.field("infohash", pa.string(), nullable=False),
        pa.field("name", pa.string(), nullable=False),
        pa.field("season", pa.int32()),
        pa.field("episode", pa.int32()),
        pa.field("quality", pa.string()),
        pa.field("size_bytes", pa.int64(), nullable=False),
        pa.field("created_at", pa.timestamp("us", tz="UTC"), nullable=False),
    ]
)

MEDIA_SCHEMA = pa.schema(
    [
        pa.field("media_key", pa.string(), nullable=False),
        pa.field("media_type", pa.string(), nullable=False),
        pa.field("tmdb_id", pa.int64(), nullable=False),
        pa.field("imdb_id", pa.string()),
        pa.field("titles", pa.map_(pa.string(), pa.string()), nullable=False),
        pa.field("descriptions", pa.map_(pa.string(), pa.string()), nullable=False),
        pa.field("actors", pa.list_(pa.string()), nullable=False),
        pa.field("director", pa.string()),
        pa.field("genres", pa.list_(pa.string()), nullable=False),
        pa.field("franchise", pa.string()),
        pa.field("popularity", pa.float32(), nullable=False),
        pa.field("vote_average", pa.float32(), nullable=False),
        pa.field("vote_count", pa.int32(), nullable=False),
        pa.field("release_date", pa.string()),
        pa.field("embedding", pa.list_(pa.float32())),
        pa.field("torrents", pa.list_(TORRENT_SCHEMA), nullable=False),
        pa.field("updated_at", pa.timestamp("us", tz="UTC"), nullable=False),
    ]
)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime | None = None) -> datetime:
    if value is None:
        return utc_now()
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def normalize_infohash(value: str) -> str:
    normalized = value.strip().lower()
    if not INFOHASH_PATTERN.fullmatch(normalized):
        raise ValueError("infohash must be a 40-character hexadecimal SHA-1 value")
    return normalized


def media_key(media_type: str, tmdb_id: int) -> str:
    if media_type not in {"movie", "tv"}:
        raise ValueError("media_type must be 'movie' or 'tv'")
    if int(tmdb_id) <= 0:
        raise ValueError("tmdb_id must be positive")
    return f"{media_type}:{int(tmdb_id)}"


def torrent_record(
    *,
    infohash: str,
    name: str,
    size_bytes: int,
    season: int | None = None,
    episode: int | None = None,
    quality: str | None = None,
    created_at: datetime | None = None,
) -> dict[str, Any]:
    if not name or not name.strip():
        raise ValueError("torrent name must not be empty")
    if int(size_bytes) < 0:
        raise ValueError("size_bytes must not be negative")
    return {
        "infohash": normalize_infohash(infohash),
        "name": name,
        "season": int(season) if season is not None else None,
        "episode": int(episode) if episode is not None else None,
        "quality": quality,
        "size_bytes": int(size_bytes),
        "created_at": as_utc(created_at),
    }


def media_record(
    *,
    media_type: str,
    tmdb_id: int,
    imdb_id: str | None = None,
    titles: Mapping[str, str] | None = None,
    descriptions: Mapping[str, str] | None = None,
    actors: Iterable[str] | None = None,
    director: str | None = None,
    genres: Iterable[str] | None = None,
    franchise: str | None = None,
    popularity: float = 0.0,
    vote_average: float = 0.0,
    vote_count: int = 0,
    release_date: str | None = None,
    embedding: Iterable[float] | None = None,
    torrents: Iterable[Mapping[str, Any]] | None = None,
    updated_at: datetime | None = None,
) -> dict[str, Any]:
    vector = list(embedding) if embedding is not None else None
    if vector is not None and len(vector) != EMBEDDING_DIMENSIONS:
        raise ValueError(f"embedding must contain {EMBEDDING_DIMENSIONS} values")
    return {
        "media_key": media_key(media_type, tmdb_id),
        "media_type": media_type,
        "tmdb_id": int(tmdb_id),
        "imdb_id": imdb_id,
        "titles": dict(titles or {}),
        "descriptions": dict(descriptions or {}),
        "actors": list(actors or []),
        "director": director,
        "genres": list(genres or []),
        "franchise": franchise,
        "popularity": float(popularity),
        "vote_average": float(vote_average),
        "vote_count": int(vote_count),
        "release_date": release_date,
        "embedding": vector,
        "torrents": [dict(torrent) for torrent in (torrents or [])],
        "updated_at": as_utc(updated_at),
    }


def _map_entries(value: Mapping[str, str] | Iterable[tuple[str, str]] | None) -> list[tuple[str, str]]:
    if value is None:
        return []
    items = value.items() if isinstance(value, Mapping) else value
    return [(str(key), str(item)) for key, item in items]


def table_from_records(records: Iterable[Mapping[str, Any]]) -> pa.Table:
    rows = []
    for record in records:
        row = dict(record)
        row["titles"] = _map_entries(row.get("titles"))
        row["descriptions"] = _map_entries(row.get("descriptions"))
        rows.append(row)
    return pa.Table.from_pylist(rows, schema=MEDIA_SCHEMA)


def records_from_table(table: pa.Table) -> list[dict[str, Any]]:
    records = table.to_pylist()
    for record in records:
        record["titles"] = dict(record["titles"])
        record["descriptions"] = dict(record["descriptions"])
    return records


def write_parquet(records: Iterable[Mapping[str, Any]], destination: Any) -> pa.Table:
    table = table_from_records(records)
    pq.write_table(table, destination, compression="snappy")
    return table
