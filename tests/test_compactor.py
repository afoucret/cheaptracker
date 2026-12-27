from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

pytest.importorskip("duckdb")
pytest.importorskip("pyarrow")

import duckdb
import pyarrow.parquet as pq

import compactor.handler as compactor_module
from compactor.handler import Storage, compact
from shared.schema import (
    MEDIA_SCHEMA,
    media_record,
    records_from_table,
    torrent_record,
    write_parquet,
)

UPDATED_OLD = datetime(2024, 1, 1, tzinfo=UTC)
UPDATED_NEW = datetime(2024, 1, 2, tzinfo=UTC)


def torrent(character: str, name: str, updated_at: datetime) -> dict:
    return torrent_record(
        infohash=character * 40,
        name=name,
        size_bytes=123,
        created_at=updated_at,
    )


def media(
    tmdb_id: int,
    imdb_id: str,
    title: str,
    updated_at: datetime,
    torrents: list[dict],
    popularity: float = 1.0,
) -> dict:
    return media_record(
        media_type="movie",
        tmdb_id=tmdb_id,
        imdb_id=imdb_id,
        titles={"en": title},
        descriptions={"en": f"{title} description"},
        popularity=popularity,
        vote_average=7.5,
        vote_count=10,
        torrents=torrents,
        updated_at=updated_at,
    )


def storage(root: Path) -> Storage:
    return Storage(
        catalog=str(root / "media" / "catalog.parquet"),
        output=str(root / "media" / "catalog.parquet"),
        raw_pattern=str(root / "raw" / "**" / "*.parquet"),
    )


def test_compaction_merges_latest_metadata_and_deduplicates_torrents(tmp_path: Path) -> None:
    catalog = tmp_path / "media" / "catalog.parquet"
    raw = tmp_path / "raw" / "nested" / "records.parquet"
    catalog.parent.mkdir(parents=True)
    raw.parent.mkdir(parents=True)
    write_parquet(
        [
            media(
                2,
                "tt0000002",
                "Old title",
                UPDATED_OLD,
                [torrent("a", "old duplicate", UPDATED_OLD), torrent("c", "catalog only", UPDATED_OLD)],
            )
        ],
        catalog,
    )
    write_parquet(
        [
            media(
                2,
                "tt0000002",
                "New title",
                UPDATED_NEW,
                [torrent("a", "new duplicate", UPDATED_NEW), torrent("b", "raw only", UPDATED_NEW)],
                popularity=20,
            ),
            media(10, "tt0000001", "Second by TMDB", UPDATED_NEW, []),
        ],
        raw,
    )

    result = compact(storage(tmp_path))

    assert result["status"] == "compacted"
    assert result["media_count"] == 2
    assert result["deleted_raw"] == 1
    assert not raw.exists()
    table = pq.read_table(catalog)
    assert table.column_names == MEDIA_SCHEMA.names
    records = records_from_table(table)
    assert [record["tmdb_id"] for record in records] == [2, 10]
    assert [record["imdb_id"] for record in records] == ["tt0000002", "tt0000001"]
    merged = records[0]
    assert merged["titles"] == {"en": "New title"}
    assert merged["popularity"] == 20
    assert merged["updated_at"] == UPDATED_NEW
    assert len(merged["torrents"]) == 3
    torrents = {item["infohash"]: item for item in merged["torrents"]}
    assert set(torrents) == {"a" * 40, "b" * 40, "c" * 40}
    assert torrents["a" * 40]["name"] == "new duplicate"
    parquet_file = pq.ParquetFile(catalog)
    assert parquet_file.metadata.row_group(0).column(0).compression == "SNAPPY"


def test_raw_input_does_not_require_an_existing_catalog(tmp_path: Path) -> None:
    raw = tmp_path / "raw" / "record.parquet"
    raw.parent.mkdir(parents=True)
    write_parquet([media(1, "tt0000001", "Raw", UPDATED_NEW, [])], raw)

    result = compact(storage(tmp_path))

    assert result["status"] == "compacted"
    assert (tmp_path / "media" / "catalog.parquet").is_file()
    assert not raw.exists()


def test_absent_catalog_and_raw_inputs_are_a_noop(tmp_path: Path) -> None:
    result = compact(storage(tmp_path))

    assert result == {"status": "noop", "media_count": 0, "raw_files": 0, "deleted_raw": 0}
    assert not (tmp_path / "media" / "catalog.parquet").exists()


def test_failed_verification_preserves_raw_input(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raw = tmp_path / "raw" / "record.parquet"
    raw.parent.mkdir(parents=True)
    write_parquet([media(1, "tt0000001", "Raw", UPDATED_NEW, [])], raw)

    def fail_verification(*args: object) -> None:
        raise RuntimeError("verification failed")

    monkeypatch.setattr("compactor.handler._verify_output", fail_verification)
    with pytest.raises(RuntimeError, match="verification failed"):
        compact(storage(tmp_path))

    assert raw.exists()
    assert not (tmp_path / "media" / "catalog.parquet").exists()


def test_s3_connect_installs_httpfs_when_load_reports_it_missing(monkeypatch):
    class FakeConnection:
        def __init__(self):
            self.calls = []

        def execute(self, sql):
            self.calls.append(sql)
            if sql == "LOAD httpfs" and self.calls.count(sql) == 1:
                raise duckdb.IOException("extension not found")
            return self

    connection = FakeConnection()
    monkeypatch.setattr(compactor_module.duckdb, "connect", lambda *args, **kwargs: connection)
    configuration = Storage(
        catalog="s3://bucket/media/catalog.parquet",
        output="s3://bucket/media/catalog.parquet",
        raw_pattern="s3://bucket/raw/",
        bucket="bucket",
    )

    assert compactor_module._connect(configuration) is connection
    assert connection.calls[:3] == ["LOAD httpfs", "INSTALL httpfs", "LOAD httpfs"]


def test_raw_deletion_errors_are_not_reported_as_success(monkeypatch):
    class FakeS3:
        def delete_objects(self, **kwargs):
            return {"Errors": [{"Key": "raw/batch.parquet", "Code": "AccessDenied"}]}

    monkeypatch.setattr(compactor_module, "_s3_client", lambda storage: FakeS3())
    configuration = Storage(
        catalog="s3://bucket/media/catalog.parquet",
        output="s3://bucket/media/catalog.parquet",
        raw_pattern="s3://bucket/raw/",
        bucket="bucket",
    )
    with pytest.raises(RuntimeError, match="failed to delete 1"):
        compactor_module._delete_raw(configuration, ["s3://bucket/raw/batch.parquet"])
