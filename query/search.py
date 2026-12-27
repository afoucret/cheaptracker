from __future__ import annotations

import glob
import json
import math
import os
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import duckdb

from shared.schema import EMBEDDING_DIMENSIONS, MEDIA_SCHEMA

DEFAULT_MODEL_ID = "amazon.titan-embed-text-v2:0"
DEFAULT_LIMIT = 20
ABSOLUTE_MAX_LIMIT = 100
MAX_TORRENTS_PER_RESULT = 100
TORRENT_STRUCT_TYPE = (
    "STRUCT(infohash VARCHAR, name VARCHAR, season INTEGER, episode INTEGER, "
    "quality VARCHAR, size_bytes BIGINT, created_at TIMESTAMP WITH TIME ZONE)"
)
COLUMN_TYPES = {
    "media_key": "VARCHAR",
    "media_type": "VARCHAR",
    "tmdb_id": "BIGINT",
    "imdb_id": "VARCHAR",
    "titles": "MAP(VARCHAR, VARCHAR)",
    "descriptions": "MAP(VARCHAR, VARCHAR)",
    "actors": "VARCHAR[]",
    "director": "VARCHAR",
    "genres": "VARCHAR[]",
    "franchise": "VARCHAR",
    "popularity": "FLOAT",
    "vote_average": "FLOAT",
    "vote_count": "INTEGER",
    "release_date": "VARCHAR",
    "embedding": "FLOAT[]",
    "torrents": f"{TORRENT_STRUCT_TYPE}[]",
    "updated_at": "TIMESTAMP WITH TIME ZONE",
}
EMPTY_TORRENTS = f"CAST([] AS {TORRENT_STRUCT_TYPE}[])"


class EmbeddingError(RuntimeError):
    pass


@dataclass(frozen=True)
class Storage:
    catalog: str
    raw_pattern: str
    bucket: str | None = None
    endpoint: str | None = None
    region: str = "us-east-1"

    @property
    def s3(self) -> bool:
        return self.catalog.startswith("s3://")


@dataclass(frozen=True)
class SearchParams:
    q: str = ""
    mode: str = "hybrid"
    lang: str = "en"
    imdb_id: str = ""
    media_type: str = ""
    tmdb_id: int | None = None
    actor: str = ""
    director: str = ""
    franchise: str = ""
    genre: str = ""
    season: int | None = None
    episode: int | None = None
    sort_by: str = "relevance"
    min_rating: float | None = None
    min_votes: int | None = None
    limit: int = DEFAULT_LIMIT


def _env(env: Mapping[str, str], *names: str) -> str | None:
    for name in names:
        value = env.get(name)
        if value and value.strip():
            return value.strip()
    return None


def _local_path(root: Path, value: str) -> str:
    value = value.removeprefix("file://")
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = root / path
    return str(path)


def storage_from_env(env: Mapping[str, str] | None = None) -> Storage:
    environment = os.environ if env is None else env
    local_root = _env(environment, "QUERY_LOCAL_ROOT", "LOCAL_ROOT")
    catalog_override = _env(environment, "QUERY_CATALOG_PATH", "CATALOG_PATH")
    raw_override = _env(environment, "QUERY_RAW_PATTERN", "RAW_PATTERN")
    bucket = _env(environment, "QUERY_BUCKET", "S3_BUCKET", "MEDIA_BUCKET", "BUCKET")
    endpoint = _env(
        environment,
        "QUERY_S3_ENDPOINT",
        "S3_ENDPOINT_URL",
        "AWS_ENDPOINT_URL",
        "S3_ENDPOINT",
    )
    region = _env(environment, "S3_REGION", "AWS_REGION", "AWS_DEFAULT_REGION") or "us-east-1"

    local_override = catalog_override and not catalog_override.startswith("s3://")
    if local_root or local_override or (not bucket and raw_override):
        root = Path(local_root or ".").expanduser().resolve()
        return Storage(
            catalog=_local_path(root, catalog_override or "media/catalog.parquet"),
            raw_pattern=_local_path(root, raw_override or "raw/**/*.parquet"),
            region=region,
        )

    catalog = catalog_override or (f"s3://{bucket}/media/catalog.parquet" if bucket else None)
    if not catalog or not catalog.startswith("s3://"):
        raise ValueError("BUCKET or QUERY_LOCAL_ROOT must be configured")
    bucket = bucket or urlsplit(catalog).netloc
    raw_pattern = raw_override or f"s3://{bucket}/raw/"
    if not raw_pattern.startswith("s3://"):
        raise ValueError("Catalog and raw paths must use the same storage type")
    return Storage(
        catalog=catalog,
        raw_pattern=raw_pattern,
        bucket=bucket,
        endpoint=endpoint,
        region=region,
    )


def _text(
    params: Mapping[str, Any],
    name: str,
    default: str = "",
    maximum: int = 120,
    normalize_spaces: bool = False,
) -> str:
    value = params.get(name, default)
    if value is None:
        value = default
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    value = " ".join(value.split()) if normalize_spaces else value.strip()
    if len(value) > maximum or any(ord(character) < 32 for character in value):
        raise ValueError(f"{name} is invalid")
    return value


def _integer(
    params: Mapping[str, Any],
    name: str,
    minimum: int,
    maximum: int,
) -> int | None:
    value = params.get(name)
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be an integer") from None
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(f"{name} must be an integer")
    if isinstance(value, str) and not re.fullmatch(r"[+-]?\d+", value.strip()):
        raise ValueError(f"{name} must be an integer")
    if parsed < minimum or parsed > maximum:
        raise ValueError(f"{name} is out of range")
    return parsed


def validate_params(
    params: Mapping[str, Any] | None = None,
    *,
    default_limit: int = DEFAULT_LIMIT,
    max_limit: int = ABSOLUTE_MAX_LIMIT,
) -> SearchParams:
    values = {} if params is None else params
    if not isinstance(values, Mapping):
        raise ValueError("Query parameters must be an object")
    mode = _text(values, "mode", "hybrid", 16).lower() or "hybrid"
    if mode not in {"text", "vector", "hybrid"}:
        raise ValueError("mode must be text, vector, or hybrid")
    sort_by = _text(values, "sort_by", "relevance", 16).lower() or "relevance"
    if sort_by not in {"relevance", "popularity", "rating", "recent"}:
        raise ValueError("sort_by is invalid")
    lang = _text(values, "lang", "en", 20).lower() or "en"
    if not re.fullmatch(r"[a-z]{2,3}(?:-[a-z0-9]{2,8})?", lang):
        raise ValueError("lang is invalid")
    media_type = _text(values, "type", "", 8).lower()
    if media_type and media_type not in {"movie", "tv"}:
        raise ValueError("type must be movie or tv")
    imdb_id = _text(values, "imdb_id", "", 32).lower()
    if imdb_id and not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", imdb_id):
        raise ValueError("imdb_id is invalid")
    q = _text(values, "q", "", 200, normalize_spaces=True)
    if mode == "vector" and not q:
        raise ValueError("q is required for vector mode")
    minimum_rating = values.get("min_rating")
    if minimum_rating is None or minimum_rating == "":
        min_rating = None
    else:
        if isinstance(minimum_rating, bool):
            raise ValueError("min_rating must be a number")
        try:
            min_rating = float(minimum_rating)
        except (TypeError, ValueError):
            raise ValueError("min_rating must be a number") from None
        if not math.isfinite(min_rating) or not 0 <= min_rating <= 10:
            raise ValueError("min_rating is out of range")
    limit = _integer(values, "limit", 1, max_limit)
    return SearchParams(
        q=q,
        mode=mode,
        lang=lang,
        imdb_id=imdb_id,
        media_type=media_type,
        tmdb_id=_integer(values, "tmdb_id", 1, 9_223_372_036_854_775_807),
        actor=_text(values, "actor"),
        director=_text(values, "director"),
        franchise=_text(values, "franchise"),
        genre=_text(values, "genre"),
        season=_integer(values, "season", 0, 1000),
        episode=_integer(values, "episode", 0, 10000),
        sort_by=sort_by,
        min_rating=min_rating,
        min_votes=_integer(values, "min_votes", 0, 2_000_000_000),
        limit=limit or min(default_limit, max_limit),
    )


def _normalize_vector(values: Iterable[float]) -> list[float]:
    try:
        vector = [float(value) for value in values]
    except (TypeError, ValueError):
        raise EmbeddingError("Embedding provider returned an invalid vector") from None
    if len(vector) != EMBEDDING_DIMENSIONS or any(not math.isfinite(value) for value in vector):
        raise EmbeddingError("Embedding provider returned an invalid vector")
    norm = math.sqrt(math.fsum(value * value for value in vector))
    if not math.isfinite(norm) or norm == 0:
        raise EmbeddingError("Embedding provider returned an invalid vector")
    return [value / norm for value in vector]


class BedrockEmbedder:
    def __init__(
        self,
        region: str,
        client: Any = None,
        model_id: str | None = None,
    ) -> None:
        self.region = region
        self.client = client
        self.model_id = model_id or os.environ.get("BEDROCK_MODEL_ID", DEFAULT_MODEL_ID)

    def embed(self, text: str) -> list[float]:
        if self.client is None:
            import boto3
            from botocore.config import Config

            self.client = boto3.client(
                "bedrock-runtime",
                region_name=self.region,
                config=Config(
                    connect_timeout=1,
                    read_timeout=8,
                    retries={"total_max_attempts": 1},
                ),
            )
        try:
            response = self.client.invoke_model(
                modelId=self.model_id,
                contentType="application/json",
                accept="application/json",
                body=json.dumps(
                    {"inputText": text, "dimensions": EMBEDDING_DIMENSIONS, "normalize": True}
                ),
            )
            body = response["body"]
            payload = json.loads(body.read() if hasattr(body, "read") else body)
            return _normalize_vector(payload["embedding"])
        except EmbeddingError:
            raise
        except Exception:
            raise EmbeddingError("Embedding provider request failed") from None


def _sql_string(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _split_s3(path: str) -> tuple[str, str]:
    parts = urlsplit(path)
    if parts.scheme != "s3" or not parts.netloc:
        raise ValueError("Invalid S3 path")
    return parts.netloc, parts.path.lstrip("/")


def _s3_client(storage: Storage) -> Any:
    import boto3

    kwargs: dict[str, Any] = {"region_name": storage.region}
    if storage.endpoint:
        kwargs["endpoint_url"] = storage.endpoint
    return boto3.client("s3", **kwargs)


def _object_exists(client: Any, path: str) -> bool:
    from botocore.exceptions import ClientError

    bucket, key = _split_s3(path)
    try:
        client.head_object(Bucket=bucket, Key=key)
        return True
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code in {"404", "NoSuchKey", "NotFound", "NoSuchBucket"}:
            return False
        raise


def _raw_objects(client: Any, storage: Storage) -> list[str]:
    bucket, pattern = _split_s3(storage.raw_pattern)
    wildcard_positions = [position for position in (pattern.find("*"), pattern.find("?")) if position >= 0]
    prefix = pattern[: min(wildcard_positions)] if wildcard_positions else pattern
    if prefix and not prefix.endswith("/") and not wildcard_positions:
        prefix = prefix.rsplit("/", 1)[0] + "/" if "/" in prefix else ""
    paths = []
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            key = item.get("Key", "")
            if key.endswith(".parquet"):
                paths.append(f"s3://{bucket}/{key}")
    return sorted(paths)


def _inputs(storage: Storage) -> list[str]:
    if storage.s3:
        client = _s3_client(storage)
        catalog = [storage.catalog] if _object_exists(client, storage.catalog) else []
        return catalog + _raw_objects(client, storage)
    catalog = [storage.catalog] if Path(storage.catalog).is_file() else []
    raw = sorted(path for path in glob.glob(storage.raw_pattern, recursive=True) if Path(path).is_file())
    return catalog + raw


def _connect(storage: Storage) -> duckdb.DuckDBPyConnection:
    if not storage.s3:
        return duckdb.connect()
    extension_directory = _env(os.environ, "DUCKDB_EXTENSION_DIRECTORY") or "/tmp/.duckdb/extensions"
    connection = duckdb.connect(config={"extension_directory": extension_directory})
    connection.execute("LOAD httpfs")
    connection.execute(f"SET s3_region={_sql_string(storage.region)}")
    if storage.endpoint:
        endpoint = urlsplit(storage.endpoint if "://" in storage.endpoint else f"//{storage.endpoint}")
        connection.execute(f"SET s3_endpoint={_sql_string(endpoint.netloc or endpoint.path)}")
        connection.execute("SET s3_url_style='path'")
        connection.execute(f"SET s3_use_ssl={'true' if endpoint.scheme == 'https' else 'false'}")
    access_key = _env(os.environ, "S3_ACCESS_KEY_ID", "AWS_ACCESS_KEY_ID")
    secret_key = _env(os.environ, "S3_SECRET_ACCESS_KEY", "AWS_SECRET_ACCESS_KEY")
    session_token = _env(os.environ, "S3_SESSION_TOKEN", "AWS_SESSION_TOKEN")
    if access_key:
        connection.execute(f"SET s3_access_key_id={_sql_string(access_key)}")
    if secret_key:
        connection.execute(f"SET s3_secret_access_key={_sql_string(secret_key)}")
    if session_token:
        connection.execute(f"SET s3_session_token={_sql_string(session_token)}")
    return connection


def _missing_value(name: str) -> str:
    media_key = 'CAST("media_key" AS VARCHAR)'
    defaults = {
        "media_type": f"split_part({media_key}, ':', 1)",
        "tmdb_id": f"TRY_CAST(split_part({media_key}, ':', 2) AS BIGINT)",
        "titles": "MAP {}",
        "descriptions": "MAP {}",
        "actors": "CAST([] AS VARCHAR[])",
        "genres": "CAST([] AS VARCHAR[])",
        "popularity": "CAST(0 AS FLOAT)",
        "vote_average": "CAST(0 AS FLOAT)",
        "vote_count": "CAST(0 AS INTEGER)",
        "torrents": EMPTY_TORRENTS,
        "updated_at": "CURRENT_TIMESTAMP",
    }
    return defaults.get(name, f"CAST(NULL AS {COLUMN_TYPES[name]})")


def _normalized_view(connection: duckdb.DuckDBPyConnection) -> None:
    columns = {row[0] for row in connection.execute("DESCRIBE source").fetchall()}
    if "media_key" not in columns:
        raise ValueError("Parquet inputs must contain media_key")
    expressions = []
    nonnull = {
        "media_type",
        "tmdb_id",
        "titles",
        "descriptions",
        "actors",
        "genres",
        "popularity",
        "vote_average",
        "vote_count",
        "torrents",
        "updated_at",
    }
    for name in MEDIA_SCHEMA.names:
        target_type = COLUMN_TYPES[name]
        value = f'CAST("{name}" AS {target_type})' if name in columns else _missing_value(name)
        if name in nonnull:
            value = f"COALESCE({value}, {_missing_value(name)})"
        expressions.append(f"{value} AS \"{name}\"")
    connection.execute(
        f"CREATE VIEW normalized_rows AS SELECT {', '.join(expressions)} FROM source WHERE \"media_key\" IS NOT NULL"
    )
    metadata_names = [name for name in MEDIA_SCHEMA.names if name not in {"media_key", "torrents"}]
    metadata = ", ".join(
        f"MAX(\"{name}\") AS \"{name}\""
        if name == "updated_at"
        else f"arg_max(\"{name}\", \"updated_at\") AS \"{name}\""
        for name in metadata_names
    )
    final_columns = ", ".join(
        f"COALESCE(t.torrents, {EMPTY_TORRENTS}) AS torrents"
        if name == "torrents"
        else f"m.\"{name}\""
        for name in MEDIA_SCHEMA.names
    )
    connection.execute(
        f"""
        CREATE VIEW normalized AS
        WITH metadata AS (
            SELECT media_key, {metadata}
            FROM normalized_rows
            GROUP BY media_key
        ),
        all_torrents AS (
            SELECT media_key, UNNEST(torrents) AS torrent
            FROM normalized_rows
            WHERE torrents IS NOT NULL
        ),
        ranked_torrents AS (
            SELECT media_key, torrent,
                row_number() OVER (
                    PARTITION BY media_key, torrent.infohash
                    ORDER BY torrent.created_at DESC NULLS LAST, torrent.name DESC
                ) AS position
            FROM all_torrents
        ),
        merged_torrents AS (
            SELECT media_key,
                list(torrent ORDER BY torrent.created_at DESC NULLS LAST, torrent.infohash) AS torrents
            FROM ranked_torrents
            WHERE position = 1
            GROUP BY media_key
        )
        SELECT {final_columns}
        FROM metadata m
        LEFT JOIN merged_torrents t USING (media_key)
        """
    )


def _torrent_predicate() -> str:
    return (
        "(p.season IS NULL OR t.season = p.season) AND "
        "(p.episode IS NULL OR t.episode = p.episode OR "
        "(p.season IS NOT NULL AND t.episode IS NULL))"
    )


def _search_query(sort_by: str) -> str:
    order_by = {
        "relevance": "relevance DESC, popularity DESC, media_key ASC",
        "popularity": "popularity DESC, relevance DESC, media_key ASC",
        "rating": "vote_average DESC, vote_count DESC, relevance DESC, media_key ASC",
        "recent": "release_date DESC NULLS LAST, updated_at DESC NULLS LAST, media_key ASC",
    }[sort_by]
    torrent_predicate = _torrent_predicate()
    return f"""
        WITH raw_params AS (
            SELECT
                CAST(? AS VARCHAR) AS q,
                CAST(? AS VARCHAR) AS mode,
                CAST(? AS VARCHAR) AS lang,
                CAST(? AS FLOAT[{EMBEDDING_DIMENSIONS}]) AS query_embedding,
                CAST(? AS VARCHAR) AS imdb_id,
                CAST(? AS VARCHAR) AS media_type,
                CAST(? AS BIGINT) AS tmdb_id,
                CAST(? AS VARCHAR) AS actor,
                CAST(? AS VARCHAR) AS director,
                CAST(? AS VARCHAR) AS franchise,
                CAST(? AS VARCHAR) AS genre,
                CAST(? AS INTEGER) AS season,
                CAST(? AS INTEGER) AS episode,
                CAST(? AS DOUBLE) AS min_rating,
                CAST(? AS BIGINT) AS min_votes
        ),
        params AS (
            SELECT
                *,
                replace(replace(replace(q, '!', '!!'), '%', '!%'), '_', '!_') AS q_like,
                replace(replace(replace(actor, '!', '!!'), '%', '!%'), '_', '!_') AS actor_like,
                replace(replace(replace(director, '!', '!!'), '%', '!%'), '_', '!_') AS director_like,
                replace(replace(replace(franchise, '!', '!!'), '%', '!%'), '_', '!_') AS franchise_like,
                replace(replace(replace(genre, '!', '!!'), '%', '!%'), '_', '!_') AS genre_like
            FROM raw_params
        ),
        embedded AS (
            SELECT
                n.*,
                p.q, p.q_like, p.mode, p.lang,
                COALESCE(
                    element_at(n.titles, p.lang)[1],
                    element_at(n.titles, 'en')[1],
                    (map_entries(n.titles))[1].value,
                    ''
                ) AS localized_title,
                COALESCE(
                    element_at(n.descriptions, p.lang)[1],
                    element_at(n.descriptions, 'en')[1],
                    (map_entries(n.descriptions))[1].value,
                    ''
                ) AS localized_description,
                CASE
                    WHEN p.q = '' OR n.embedding IS NULL OR p.query_embedding IS NULL
                        OR len(n.embedding) != {EMBEDDING_DIMENSIONS}
                    THEN NULL
                    ELSE array_cosine_similarity(
                        CAST(n.embedding AS FLOAT[{EMBEDDING_DIMENSIONS}]), p.query_embedding
                    )
                END AS cosine
            FROM normalized n
            CROSS JOIN params p
        ),
        scored AS (
            SELECT
                *,
                CASE WHEN cosine IS NOT NULL AND isfinite(cosine) THEN cosine ELSE NULL END AS vector_score,
                CASE
                    WHEN q = '' THEN 0.0
                    ELSE COALESCE(list_max(list_transform(
                        map_entries(titles),
                        entry -> jaro_winkler_similarity(lower(entry.value), lower(q))
                    )), 0.0)
                END AS fuzzy_score
            FROM embedded
        ),
        text_scored AS (
            SELECT
                *,
                GREATEST(
                    CASE WHEN fuzzy_score >= 0.80 THEN fuzzy_score ELSE 0.0 END,
                    CASE
                        WHEN q != '' AND len(list_filter(
                            map_entries(titles), entry -> entry.value ILIKE '%' || q_like || '%' ESCAPE '!'
                        )) > 0
                        THEN 1.0 ELSE 0.0
                    END,
                    CASE
                        WHEN q != '' AND len(list_filter(
                            map_entries(descriptions), entry -> entry.value ILIKE '%' || q_like || '%' ESCAPE '!'
                        )) > 0
                        THEN 0.75 ELSE 0.0
                    END,
                    CASE
                        WHEN q != '' AND len(list_filter(
                            torrents, torrent -> torrent.name ILIKE '%' || q_like || '%' ESCAPE '!'
                        )) > 0
                        THEN 0.60 ELSE 0.0
                    END
                ) AS text_score
            FROM scored
        ),
        matched AS (
            SELECT *, q != '' AND text_score > 0 AS text_match
            FROM text_scored
        ),
        based AS (
            SELECT
                *,
                CASE
                    WHEN q = '' THEN 1.0
                    WHEN mode = 'text' THEN text_score
                    WHEN mode = 'vector' THEN COALESCE(vector_score, 0.0)
                    ELSE 0.65 * text_score + 0.35 * COALESCE(vector_score, 0.0)
                END AS base_score
            FROM matched
        ),
        ranked AS (
            SELECT
                b.*,
                base_score * (
                    1 + 0.15 * log10(GREATEST(COALESCE(popularity, 0), 0) + 1)
                ) AS relevance
            FROM based b
            CROSS JOIN params p
            WHERE
                (p.imdb_id = '' OR b.imdb_id = p.imdb_id)
                AND (p.media_type = '' OR b.media_type = p.media_type)
                AND (p.tmdb_id IS NULL OR b.tmdb_id = p.tmdb_id)
                AND (
                    p.actor = '' OR len(list_filter(
                        b.actors,
                        actor -> actor ILIKE '%' || p.actor_like || '%' ESCAPE '!'
                            OR jaro_winkler_similarity(lower(actor), lower(p.actor)) >= 0.84
                    )) > 0
                )
                AND (
                    p.director = '' OR COALESCE(
                        b.director ILIKE '%' || p.director_like || '%' ESCAPE '!'
                            OR jaro_winkler_similarity(lower(b.director), lower(p.director)) >= 0.84,
                        FALSE
                    )
                )
                AND (
                    p.franchise = '' OR COALESCE(
                        b.franchise ILIKE '%' || p.franchise_like || '%' ESCAPE '!'
                            OR jaro_winkler_similarity(lower(b.franchise), lower(p.franchise)) >= 0.84,
                        FALSE
                    )
                )
                AND (
                    p.genre = '' OR COALESCE(
                        array_to_string(b.genres, ' ') ILIKE '%' || p.genre_like || '%' ESCAPE '!', FALSE
                    )
                )
                AND (p.min_rating IS NULL OR b.vote_average >= p.min_rating)
                AND (p.min_votes IS NULL OR b.vote_count >= p.min_votes)
                AND (
                    (p.season IS NULL AND p.episode IS NULL)
                    OR len(list_filter(
                        b.torrents, t -> {torrent_predicate}
                    )) > 0
                )
                AND (
                    p.q = ''
                    OR (p.mode = 'text' AND b.text_match)
                    OR (p.mode = 'vector' AND b.vector_score IS NOT NULL)
                    OR (p.mode = 'hybrid' AND (b.text_match OR b.vector_score IS NOT NULL))
                )
        )
        SELECT
            b.media_key,
            b.media_type,
            b.tmdb_id,
            b.imdb_id,
            b.localized_title AS title,
            b.localized_description AS description,
            b.lang,
            b.actors,
            b.director,
            b.genres,
            b.franchise,
            b.popularity,
            b.vote_average,
            b.vote_count,
            b.release_date,
            b.base_score,
            b.relevance AS score,
            b.relevance,
            list_slice(
                list_filter(b.torrents, t -> {torrent_predicate}), 1, {MAX_TORRENTS_PER_RESULT}
            ) AS torrents
        FROM ranked b
        CROSS JOIN params p
        ORDER BY {order_by}
        LIMIT ?
    """


def _json_value(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return value


class SearchEngine:
    def __init__(
        self,
        storage: Storage | None = None,
        embedder: Callable[[str], Iterable[float]] | Any | None = None,
        bedrock_client: Any = None,
    ) -> None:
        self.storage = storage or storage_from_env()
        self.embedder = embedder
        self.bedrock_client = bedrock_client
        configured_max = int(os.environ.get("QUERY_MAX_RESULTS", str(ABSOLUTE_MAX_LIMIT)))
        self.max_results = max(1, min(configured_max, ABSOLUTE_MAX_LIMIT))
        self.default_limit = min(DEFAULT_LIMIT, self.max_results)

    def _vector(self, params: SearchParams) -> list[float] | None:
        if not params.q or params.mode == "text":
            return None
        if self.embedder is not None:
            values = (
                self.embedder.embed(params.q)
                if hasattr(self.embedder, "embed")
                else self.embedder(params.q)
            )
            return _normalize_vector(values)
        embedder = BedrockEmbedder(self.storage.region, client=self.bedrock_client)
        return embedder.embed(params.q)

    def search(self, params: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        validated = validate_params(
            params,
            default_limit=self.default_limit,
            max_limit=self.max_results,
        )
        inputs = _inputs(self.storage)
        if not inputs:
            return []
        vector = self._vector(validated)
        for attempt in range(2):
            connection = _connect(self.storage)
            try:
                connection.read_parquet(inputs, union_by_name=True).create_view("source")
                _normalized_view(connection)
                parameters = [
                    validated.q,
                    validated.mode,
                    validated.lang,
                    vector,
                    validated.imdb_id,
                    validated.media_type,
                    validated.tmdb_id,
                    validated.actor,
                    validated.director,
                    validated.franchise,
                    validated.genre,
                    validated.season,
                    validated.episode,
                    validated.min_rating,
                    validated.min_votes,
                    validated.limit,
                ]
                cursor = connection.execute(_search_query(validated.sort_by), parameters)
                names = [column[0] for column in cursor.description]
                return [
                    {key: _json_value(value) for key, value in zip(names, row)}
                    for row in cursor.fetchall()
                ]
            except duckdb.IOException:
                if attempt == 1 or not self.storage.s3:
                    raise
                refreshed = _inputs(self.storage)
                if refreshed == inputs:
                    raise
                inputs = refreshed
                if not inputs:
                    return []
            finally:
                connection.close()
        return []


def search(
    params: Mapping[str, Any] | None = None,
    *,
    storage: Storage | None = None,
    embedder: Callable[[str], Iterable[float]] | Any | None = None,
    bedrock_client: Any = None,
) -> list[dict[str, Any]]:
    return SearchEngine(storage=storage, embedder=embedder, bedrock_client=bedrock_client).search(params)


TV_TORRENTS_CTE = """
WITH media AS (
    SELECT torrents
    FROM normalized
    WHERE media_type = 'tv' AND tmdb_id = ?
),
torrent_rows AS (
    SELECT UNNEST(torrents) AS torrent
    FROM media
)
"""


def _read_tv(
    storage: Storage | None,
    tmdb_id: int,
    reader: Callable[[duckdb.DuckDBPyConnection], Any],
) -> Any:
    configuration = storage or storage_from_env()
    inputs = _inputs(configuration)
    if not inputs:
        return None
    for attempt in range(2):
        connection = _connect(configuration)
        try:
            connection.read_parquet(inputs, union_by_name=True).create_view("source")
            _normalized_view(connection)
            exists = connection.execute(
                "SELECT count(*) FROM normalized WHERE media_type = 'tv' AND tmdb_id = ?",
                [tmdb_id],
            ).fetchone()[0]
            if not exists:
                return None
            return reader(connection)
        except duckdb.IOException:
            if attempt == 1 or not configuration.s3:
                raise
            refreshed = _inputs(configuration)
            if refreshed == inputs:
                raise
            inputs = refreshed
            if not inputs:
                return None
        finally:
            connection.close()
    return None


def _season_rows(
    connection: duckdb.DuckDBPyConnection,
    tmdb_id: int,
    season: int | None = None,
) -> list[tuple[Any, ...]]:
    sql = TV_TORRENTS_CTE + """
SELECT
    torrent.season AS season,
    count(DISTINCT torrent.episode) AS episode_count,
    count(*) AS torrent_count
FROM torrent_rows
WHERE torrent.season IS NOT NULL
"""
    parameters: list[Any] = [tmdb_id]
    if season is not None:
        sql += " AND torrent.season = ?\n"
        parameters.append(season)
    sql += "GROUP BY torrent.season ORDER BY torrent.season"
    return connection.execute(sql, parameters).fetchall()


def _episode_rows(
    connection: duckdb.DuckDBPyConnection,
    tmdb_id: int,
    season: int,
    episode: int | None = None,
) -> list[tuple[Any, ...]]:
    sql = TV_TORRENTS_CTE + """
SELECT
    torrent.episode AS episode,
    count(*) AS torrent_count
FROM torrent_rows
WHERE torrent.season = ? AND torrent.episode IS NOT NULL
"""
    parameters: list[Any] = [tmdb_id, season]
    if episode is not None:
        sql += " AND torrent.episode = ?\n"
        parameters.append(episode)
    sql += "GROUP BY torrent.episode ORDER BY torrent.episode"
    return connection.execute(sql, parameters).fetchall()


def _season_dict(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "season": row[0],
        "episode_count": row[1],
        "torrent_count": row[2],
    }


def _episode_dict(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "episode": row[0],
        "torrent_count": row[1],
    }


def list_tv_seasons(
    tmdb_id: int,
    *,
    storage: Storage | None = None,
) -> list[dict[str, Any]] | None:
    return _read_tv(
        storage,
        tmdb_id,
        lambda connection: [
            _season_dict(row) for row in _season_rows(connection, tmdb_id)
        ],
    )


def get_tv_season(
    tmdb_id: int,
    season: int,
    *,
    storage: Storage | None = None,
) -> dict[str, Any] | None:
    def reader(connection: duckdb.DuckDBPyConnection) -> dict[str, Any] | None:
        rows = _season_rows(connection, tmdb_id, season)
        return _season_dict(rows[0]) if rows else None

    return _read_tv(storage, tmdb_id, reader)


def list_tv_episodes(
    tmdb_id: int,
    season: int,
    *,
    storage: Storage | None = None,
) -> list[dict[str, Any]] | None:
    def reader(connection: duckdb.DuckDBPyConnection) -> list[dict[str, Any]] | None:
        if not _season_rows(connection, tmdb_id, season):
            return None
        return [
            _episode_dict(row)
            for row in _episode_rows(connection, tmdb_id, season)
        ]

    return _read_tv(storage, tmdb_id, reader)


def get_tv_episode(
    tmdb_id: int,
    season: int,
    episode: int,
    *,
    storage: Storage | None = None,
) -> dict[str, Any] | None:
    def reader(connection: duckdb.DuckDBPyConnection) -> dict[str, Any] | None:
        rows = _episode_rows(connection, tmdb_id, season, episode)
        if not rows:
            return None
        return {
            "season": season,
            **_episode_dict(rows[0]),
        }

    return _read_tv(storage, tmdb_id, reader)


def get_tv_episode_torrents(
    tmdb_id: int,
    season: int,
    episode: int,
    *,
    limit: int = 100,
    offset: int = 0,
    storage: Storage | None = None,
) -> dict[str, Any] | None:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer between 1 and 100")
    if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 2_147_483_647:
        raise ValueError("offset must be an integer between 0 and 2147483647")

    def reader(connection: duckdb.DuckDBPyConnection) -> dict[str, Any] | None:
        parameters = [tmdb_id, season, episode]
        total = connection.execute(
            TV_TORRENTS_CTE
            + "SELECT count(*) FROM torrent_rows WHERE torrent.season = ? AND torrent.episode = ?",
            parameters,
        ).fetchone()[0]
        if not total:
            return None
        rows = connection.execute(
            TV_TORRENTS_CTE
            + """
SELECT torrent
FROM torrent_rows
WHERE torrent.season = ? AND torrent.episode = ?
ORDER BY torrent.infohash
LIMIT ? OFFSET ?
""",
            parameters + [limit, offset],
        ).fetchall()
        return {
            "total": total,
            "count": len(rows),
            "offset": offset,
            "torrents": [_json_value(row[0]) for row in rows],
        }

    return _read_tv(storage, tmdb_id, reader)
