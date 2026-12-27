from datetime import datetime, timezone

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from shared.schema import (
    EMBEDDING_DIMENSIONS,
    MEDIA_SCHEMA,
    media_record,
    records_from_table,
    table_from_records,
    torrent_record,
    write_parquet,
)


def sample_record():
    return media_record(
        media_type="tv",
        tmdb_id=1396,
        imdb_id="tt0903747",
        titles={"en": "Breaking Bad", "fr": "Breaking Bad"},
        descriptions={"en": "A chemistry teacher", "fr": "Un professeur de chimie"},
        actors=["Bryan Cranston", "Aaron Paul"],
        director="Vince Gilligan",
        genres=["Drama", "Crime"],
        franchise=None,
        popularity=123.4,
        vote_average=8.9,
        vote_count=15000,
        release_date="2008-01-20",
        embedding=[0.25] * EMBEDDING_DIMENSIONS,
        torrents=[
            torrent_record(
                infohash="A" * 40,
                name="Breaking.Bad.S02E10.1080p.WEB-DL",
                size_bytes=1_500_000_000,
                season=2,
                episode=10,
                quality="1080p",
                created_at=datetime(2025, 1, 2, tzinfo=timezone.utc),
            )
        ],
        updated_at=datetime(2025, 1, 3, tzinfo=timezone.utc),
    )


def test_media_schema_has_denormalized_nested_torrents():
    assert MEDIA_SCHEMA.field("media_key").type == pa.string()
    assert MEDIA_SCHEMA.field("titles").type == pa.map_(pa.string(), pa.string())
    assert MEDIA_SCHEMA.field("descriptions").type == pa.map_(pa.string(), pa.string())
    assert MEDIA_SCHEMA.field("tmdb_id").type == pa.int64()
    assert MEDIA_SCHEMA.field("vote_count").type == pa.int32()
    assert MEDIA_SCHEMA.field("updated_at").type == pa.timestamp("us", tz="UTC")
    torrent_type = MEDIA_SCHEMA.field("torrents").type.value_type
    assert torrent_type.field("infohash").type == pa.string()
    assert torrent_type.field("season").type == pa.int32()
    assert torrent_type.field("episode").type == pa.int32()
    assert torrent_type.field("size_bytes").type == pa.int64()


def test_parquet_round_trip_preserves_maps_vectors_and_nested_torrents(tmp_path):
    destination = tmp_path / "catalog.parquet"
    table = write_parquet([sample_record()], destination)

    assert table.num_rows == 1
    assert pq.read_table(destination).schema.equals(MEDIA_SCHEMA)
    restored = records_from_table(pq.read_table(destination))[0]
    assert restored["media_key"] == "tv:1396"
    assert restored["titles"] == {"en": "Breaking Bad", "fr": "Breaking Bad"}
    assert restored["descriptions"]["fr"] == "Un professeur de chimie"
    assert restored["embedding"] == pytest.approx([0.25] * EMBEDDING_DIMENSIONS)
    assert restored["torrents"][0]["infohash"] == "a" * 40
    assert restored["torrents"][0]["season"] == 2
    assert restored["torrents"][0]["episode"] == 10
    assert restored["torrents"][0]["created_at"].tzinfo is not None


def test_empty_record_set_writes_a_valid_schema_only_file(tmp_path):
    destination = tmp_path / "empty.parquet"
    table = write_parquet([], destination)

    assert table.num_rows == 0
    assert pq.read_table(destination).schema.equals(MEDIA_SCHEMA)


def test_invalid_infohash_and_embedding_are_rejected():
    with pytest.raises(ValueError, match="infohash"):
        torrent_record(infohash="not-sha1", name="example", size_bytes=1)
    with pytest.raises(ValueError, match="256"):
        media_record(media_type="movie", tmdb_id=1, embedding=[0.0] * 12)
    with pytest.raises(ValueError, match="media_type"):
        media_record(media_type="person", tmdb_id=1)


def test_map_entries_are_normalized_deterministically():
    record = sample_record()
    record["titles"] = [("fr", "Breaking Bad"), ("en", "Breaking Bad")]
    table = table_from_records([record])
    assert dict(table.column("titles")[0].as_py()) == {
        "fr": "Breaking Bad",
        "en": "Breaking Bad",
    }
