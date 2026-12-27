from __future__ import annotations

from datetime import UTC, datetime
import io
import os
import socket

import boto3
import duckdb
import pytest
from moto.server import ThreadedMotoServer

from compactor.handler import Storage as CompactorStorage, compact
from query.search import (
    Storage as QueryStorage,
    get_tv_episode_torrents,
    list_tv_seasons,
    search,
)
from shared.schema import media_record, torrent_record, write_parquet

pytestmark = pytest.mark.s3_integration


def put_record(s3, bucket: str, key: str, record: dict) -> None:
    buffer = io.BytesIO()
    write_parquet([record], buffer)
    s3.put_object(Bucket=bucket, Key=key, Body=buffer.getvalue())


def test_moto_s3_compaction_and_query_with_duckdb_httpfs(tmp_path, monkeypatch):
    if os.environ.get("RUN_S3_INTEGRATION") != "1":
        pytest.skip("set RUN_S3_INTEGRATION=1 and DUCKDB_EXTENSION_DIRECTORY to run the loopback S3 test")
    extension_directory = os.environ.get("DUCKDB_EXTENSION_DIRECTORY")
    if not extension_directory:
        pytest.skip("DUCKDB_EXTENSION_DIRECTORY must point to a directory with httpfs installed")
    connection = duckdb.connect(config={"extension_directory": extension_directory})
    connection.execute("LOAD httpfs")
    connection.close()

    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("COMPACTOR_TEMP_DIR", str(tmp_path))

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    listener.close()
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=port, verbose=False)
    server.start()
    endpoint = f"http://127.0.0.1:{port}"
    bucket = "cheaptracker-test"
    try:
        s3 = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1")
        s3.create_bucket(Bucket=bucket)
        old_date = datetime(2025, 1, 1, tzinfo=UTC)
        new_date = datetime(2025, 1, 2, tzinfo=UTC)
        old = media_record(
            media_type="movie",
            tmdb_id=1,
            imdb_id="tt0000001",
            titles={"en": "Old title"},
            descriptions={"en": "Old description"},
            torrents=[torrent_record(infohash="a" * 40, name="old", size_bytes=1, created_at=old_date)],
            updated_at=old_date,
        )
        new = media_record(
            media_type="movie",
            tmdb_id=1,
            imdb_id="tt0000001",
            titles={"en": "New title"},
            descriptions={"en": "New description"},
            torrents=[
                torrent_record(infohash="a" * 40, name="new", size_bytes=1, created_at=new_date),
                torrent_record(infohash="b" * 40, name="raw", size_bytes=2, created_at=new_date),
            ],
            updated_at=new_date,
        )
        put_record(s3, bucket, "media/catalog.parquet", old)
        put_record(s3, bucket, "raw/2025/01/02/batch.parquet", new)

        compactor_storage = CompactorStorage(
            catalog=f"s3://{bucket}/media/catalog.parquet",
            output=f"s3://{bucket}/media/catalog.parquet",
            raw_pattern=f"s3://{bucket}/raw/",
            bucket=bucket,
            endpoint=endpoint,
            region="us-east-1",
        )
        result = compact(compactor_storage)
        assert result["media_count"] == 1
        assert result["deleted_raw"] == 1
        assert s3.list_objects_v2(Bucket=bucket, Prefix="raw/").get("KeyCount", 0) == 0

        query_storage = QueryStorage(
            catalog=f"s3://{bucket}/media/catalog.parquet",
            raw_pattern=f"s3://{bucket}/raw/",
            bucket=bucket,
            endpoint=endpoint,
            region="us-east-1",
        )
        results = search({"q": "New title", "mode": "text"}, storage=query_storage)
        assert len(results) == 1
        assert results[0]["title"] == "New title"
        assert len(results[0]["torrents"]) == 2

        raw_only = media_record(
            media_type="movie",
            tmdb_id=2,
            imdb_id="tt0000002",
            titles={"en": "Raw only"},
            descriptions={"en": "Immediate visibility"},
            updated_at=new_date,
        )
        put_record(s3, bucket, "raw/2025/01/03/immediate.parquet", raw_only)
        immediate = search({"q": "Raw only", "mode": "text"}, storage=query_storage)
        assert [item["media_key"] for item in immediate] == ["movie:2"]

        tv_raw = media_record(
            media_type="tv",
            tmdb_id=1396,
            titles={"en": "Breaking Bad"},
            descriptions={"en": "TV raw batch"},
            torrents=[
                torrent_record(
                    infohash="c" * 40,
                    name="S02E10",
                    size_bytes=3,
                    season=2,
                    episode=10,
                    created_at=new_date,
                ),
                torrent_record(
                    infohash="d" * 40,
                    name="Season 2 pack",
                    size_bytes=4,
                    season=2,
                    created_at=new_date,
                ),
            ],
            updated_at=new_date,
        )
        put_record(s3, bucket, "raw/2025/01/04/tv.parquet", tv_raw)
        seasons = list_tv_seasons(1396, storage=query_storage)
        assert seasons == [{"season": 2, "episode_count": 1, "torrent_count": 2}]
        episode_page = get_tv_episode_torrents(1396, 2, 10, storage=query_storage)
        assert episode_page["total"] == 1
        assert episode_page["torrents"][0]["name"] == "S02E10"
    finally:
        server.stop()
