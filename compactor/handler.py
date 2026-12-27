from __future__ import annotations

import glob
import json
import os
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import duckdb

from shared.schema import MEDIA_SCHEMA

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


@dataclass(frozen=True)
class Storage:
    catalog: str
    output: str
    raw_pattern: str
    bucket: str | None = None
    endpoint: str | None = None
    region: str = "us-east-1"

    @property
    def s3(self) -> bool:
        return self.catalog.startswith("s3://")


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
    local_root = _env(environment, "COMPACTOR_LOCAL_ROOT", "LOCAL_ROOT")
    catalog_override = _env(environment, "COMPACTOR_CATALOG_PATH", "CATALOG_PATH")
    raw_override = _env(environment, "COMPACTOR_RAW_PATTERN", "RAW_PATTERN")
    output_override = _env(environment, "COMPACTOR_OUTPUT_PATH", "OUTPUT_PATH")
    bucket = _env(environment, "COMPACTOR_BUCKET", "S3_BUCKET", "MEDIA_BUCKET", "BUCKET")
    endpoint = _env(
        environment,
        "COMPACTOR_S3_ENDPOINT",
        "S3_ENDPOINT_URL",
        "AWS_ENDPOINT_URL",
        "S3_ENDPOINT",
    )
    region = _env(environment, "S3_REGION", "AWS_REGION", "AWS_DEFAULT_REGION") or "us-east-1"

    local_override = catalog_override and not catalog_override.startswith("s3://")
    if local_root or local_override or (not bucket and (raw_override or output_override)):
        root = Path(local_root or ".").expanduser().resolve()
        catalog = _local_path(root, catalog_override or "media/catalog.parquet")
        raw_pattern = _local_path(root, raw_override or "raw/**/*.parquet")
        output = _local_path(root, output_override or catalog_override or "media/catalog.parquet")
        return Storage(catalog=catalog, output=output, raw_pattern=raw_pattern, region=region)

    catalog = catalog_override or (f"s3://{bucket}/media/catalog.parquet" if bucket else None)
    if not catalog or not catalog.startswith("s3://"):
        raise ValueError("BUCKET or COMPACTOR_LOCAL_ROOT must be configured")
    catalog_parts = urlsplit(catalog)
    bucket = bucket or catalog_parts.netloc
    if not bucket:
        raise ValueError("A valid S3 catalog path or bucket is required")
    raw_pattern = raw_override or f"s3://{bucket}/raw/"
    output = output_override or catalog
    if not raw_pattern.startswith("s3://") or not output.startswith("s3://"):
        raise ValueError("Catalog, raw, and output paths must all use the same storage type")
    return Storage(
        catalog=catalog,
        output=output,
        raw_pattern=raw_pattern,
        bucket=bucket,
        endpoint=endpoint,
        region=region,
    )


def _sql_string(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _s3_client(storage: Storage) -> Any:
    import boto3

    kwargs: dict[str, Any] = {"region_name": storage.region}
    if storage.endpoint:
        kwargs["endpoint_url"] = storage.endpoint
    return boto3.client("s3", **kwargs)


def _split_s3(path: str) -> tuple[str, str]:
    parts = urlsplit(path)
    if parts.scheme != "s3" or not parts.netloc:
        raise ValueError("Invalid S3 path")
    return parts.netloc, parts.path.lstrip("/")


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
    keys: list[str] = []
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            key = item.get("Key", "")
            if key.endswith(".parquet"):
                keys.append(f"s3://{bucket}/{key}")
    return sorted(keys)


def _inputs(storage: Storage) -> tuple[list[str], list[str]]:
    if storage.s3:
        client = _s3_client(storage)
        catalog = [storage.catalog] if _object_exists(client, storage.catalog) else []
        raw = _raw_objects(client, storage)
        return catalog + raw, raw

    catalog_path = Path(storage.catalog)
    catalog = [str(catalog_path)] if catalog_path.is_file() else []
    raw = sorted(path for path in glob.glob(storage.raw_pattern, recursive=True) if Path(path).is_file())
    return catalog + raw, raw


def _connect(storage: Storage) -> duckdb.DuckDBPyConnection:
    if not storage.s3:
        return duckdb.connect()
    extension_directory = _env(os.environ, "DUCKDB_EXTENSION_DIRECTORY") or "/tmp/.duckdb/extensions"
    connection = duckdb.connect(config={"extension_directory": extension_directory})
    try:
        connection.execute("LOAD httpfs")
    except duckdb.Error:
        connection.execute("INSTALL httpfs")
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
    for name in MEDIA_SCHEMA.names:
        target_type = COLUMN_TYPES[name]
        value = f'CAST("{name}" AS {target_type})' if name in columns else _missing_value(name)
        if name in {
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
        }:
            value = f"COALESCE({value}, {_missing_value(name)})"
        expressions.append(f"{value} AS \"{name}\"")
    connection.execute(
        f"CREATE VIEW normalized AS SELECT {', '.join(expressions)} FROM source WHERE \"media_key\" IS NOT NULL"
    )


def _compaction_query() -> str:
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
    return f"""
        WITH metadata AS (
            SELECT media_key, {metadata}
            FROM normalized
            GROUP BY media_key
        ),
        all_torrents AS (
            SELECT media_key, UNNEST(torrents) AS torrent
            FROM normalized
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
        ORDER BY m.imdb_id ASC NULLS LAST, m.media_key ASC
    """


def _verify_output(
    connection: duckdb.DuckDBPyConnection,
    path: str,
    expected_media: int,
) -> None:
    connection.execute("DROP VIEW IF EXISTS verification")
    connection.read_parquet(path).create_view("verification")
    names = [row[0] for row in connection.execute("DESCRIBE verification").fetchall()]
    if names != MEDIA_SCHEMA.names:
        raise RuntimeError("Compacted catalog schema verification failed")
    row = connection.execute(
        "SELECT count(*), count(DISTINCT media_key) FROM verification"
    ).fetchone()
    if row is None or row[0] != expected_media or row[1] != expected_media:
        raise RuntimeError("Compacted catalog count verification failed")
    missing = connection.execute(
        """
        SELECT count(*) FROM (
            SELECT media_key FROM normalized
            EXCEPT
            SELECT media_key FROM verification
        )
        """
    ).fetchone()[0]
    if missing:
        raise RuntimeError("Compacted catalog media key verification failed")
    duplicate_torrents = connection.execute(
        """
        SELECT count(*) FROM (
            SELECT media_key, torrent.infohash
            FROM (
                SELECT media_key, UNNEST(torrents) AS torrent
                FROM verification
            )
            GROUP BY media_key, torrent.infohash
            HAVING count(*) > 1
        )
        """
    ).fetchone()[0]
    if duplicate_torrents:
        raise RuntimeError("Compacted catalog torrent verification failed")


def _temporary_output(storage: Storage) -> str:
    if storage.s3:
        directory = Path(_env(os.environ, "COMPACTOR_TEMP_DIR") or "/tmp")
    else:
        directory = Path(storage.output).parent
    directory.mkdir(parents=True, exist_ok=True)
    return str(directory / f"cheaptracker-catalog-{uuid.uuid4().hex}.parquet")


def _promote(storage: Storage, temporary: str) -> None:
    if storage.s3:
        output_bucket, output_key = _split_s3(storage.output)
        _s3_client(storage).upload_file(temporary, output_bucket, output_key)
        return
    output = Path(storage.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    os.replace(temporary, output)


def _delete_raw(storage: Storage, raw: list[str]) -> int:
    if not raw:
        return 0
    if not storage.s3:
        for path in raw:
            Path(path).unlink(missing_ok=True)
        return len(raw)
    client = _s3_client(storage)
    bucket_name = storage.bucket or _split_s3(storage.catalog)[0]
    deleted = 0
    for offset in range(0, len(raw), 1000):
        batch = raw[offset : offset + 1000]
        objects = []
        for path in batch:
            bucket, key = _split_s3(path)
            if bucket != bucket_name:
                raise ValueError("Raw objects must belong to the configured bucket")
            objects.append({"Key": key})
        if objects:
            response = client.delete_objects(Bucket=bucket_name, Delete={"Objects": objects, "Quiet": True})
            errors = response.get("Errors", [])
            if errors:
                raise RuntimeError(f"S3 failed to delete {len(errors)} processed raw objects")
            deleted += len(objects)
    return deleted


def compact(storage: Storage | None = None) -> dict[str, Any]:
    configuration = storage or storage_from_env()
    inputs, raw = _inputs(configuration)
    if not inputs:
        return {"status": "noop", "media_count": 0, "raw_files": 0, "deleted_raw": 0}

    connection = _connect(configuration)
    temporary: str | None = None
    try:
        connection.read_parquet(inputs, union_by_name=True).create_view("source")
        _normalized_view(connection)
        expected_media = connection.execute(
            "SELECT count(DISTINCT media_key) FROM normalized"
        ).fetchone()[0]
        query = _compaction_query()
        temporary = _temporary_output(configuration)
        connection.execute(
            f"COPY ({query}) TO {_sql_string(temporary)} (FORMAT PARQUET, COMPRESSION SNAPPY)"
        )
        _verify_output(connection, temporary, expected_media)
        _promote(configuration, temporary)
        _verify_output(connection, configuration.output, expected_media)
    finally:
        connection.close()
        if temporary:
            Path(temporary).unlink(missing_ok=True)

    deleted = _delete_raw(configuration, raw)
    return {
        "status": "compacted",
        "media_count": expected_media,
        "raw_files": len(raw),
        "deleted_raw": deleted,
        "catalog": configuration.output,
    }


def lambda_handler(event: Mapping[str, Any] | None = None, context: Any = None) -> dict[str, Any]:
    return compact()


def handler(event: Mapping[str, Any] | None = None, context: Any = None) -> dict[str, Any]:
    return lambda_handler(event, context)


def main() -> dict[str, Any]:
    return compact()


if __name__ == "__main__":
    print(json.dumps(main(), default=str))
