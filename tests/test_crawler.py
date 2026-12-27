from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import struct

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from botocore.exceptions import ClientError

import crawler.handler as handler_module
from crawler.handler import BedrockEmbedder, async_handler, build_media_records, write_output
from crawler.metadata import MetadataError, MetadataFetcher, TorrentMetadata, parse_info_dictionary
from crawler.dht import bencode_decode, bencode_decode_prefix, bencode_encode
from crawler.tmdb import APPEND_TO_RESPONSE, CACHE_VERSION, TMDBClient, TMDBError, extract_media_fields


def movie_details():
    return {
        "id": 42,
        "title": "English title",
        "overview": "English overview",
        "imdb_id": "tt0042",
        "popularity": 12.5,
        "vote_average": 7.25,
        "vote_count": 100,
        "release_date": "2024-01-02",
        "belongs_to_collection": {"name": "Example collection"},
        "genres": [{"name": "Drama"}, {"name": "Thriller"}],
        "credits": {
            "cast": [{"name": f"Actor {index}"} for index in range(12)],
            "crew": [{"name": "A Director", "job": "Director"}],
        },
        "external_ids": {"imdb_id": "tt0042"},
        "images": {
            "backdrops": [{"file_path": "/backdrop.jpg", "width": 1920}],
            "posters": [{"file_path": "/poster.jpg", "width": 500}],
            "logos": [{"file_path": "/logo.png", "width": 300}],
        },
        "videos": {"results": [{"key": "trailer", "site": "YouTube", "type": "Trailer"}]},
        "recommendations": {"results": [{"id": 999, "title": "Unused recommendation"}]},
        "translations": {
            "translations": [
                {
                    "iso_639_1": "fr",
                    "data": {"title": "Titre français", "overview": "Résumé français"},
                }
            ]
        },
    }


def tv_details():
    return {
        "id": 7,
        "name": "Show",
        "overview": "Show overview",
        "first_air_date": "2023-03-01",
        "created_by": [{"name": "First Creator"}, {"name": "Second Creator"}],
        "credits": {"cast": [], "crew": []},
        "external_ids": {"imdb_id": "tt0007"},
        "translations": {"translations": []},
        "genres": [{"name": "Drama"}],
        "popularity": 4,
        "vote_average": 8,
        "vote_count": 20,
    }


class FakeReader:
    def __init__(self, data: bytes):
        self.data = bytearray(data)

    async def readexactly(self, size: int) -> bytes:
        if len(self.data) < size:
            raise asyncio.IncompleteReadError(bytes(self.data), size)
        result = bytes(self.data[:size])
        del self.data[:size]
        return result


class FakeWriter:
    def __init__(self):
        self.data = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        self.data.extend(data)

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return


def wire_message(message_id: int, payload: bytes = b"") -> bytes:
    body = bytes([message_id]) + payload
    return struct.pack("!I", len(body)) + body


@pytest.mark.asyncio
async def test_metadata_handshake_and_ut_metadata_exchange(monkeypatch):
    info = {b"name": b"Example.1080p", b"length": 123}
    raw_info = bencode_encode(info)
    infohash = hashlib.sha1(raw_info).digest()
    reserved = bytearray(8)
    reserved[5] |= 0x10
    peer_handshake = b"\x13BitTorrent protocol" + bytes(reserved) + infohash + b"r" * 20
    extension_handshake = wire_message(
        20,
        b"\x00" + bencode_encode({b"m": {b"ut_metadata": 2}}),
    )
    metadata_response = wire_message(
        20,
        b"\x01"
        + bencode_encode({b"msg_type": 1, b"piece": 0, b"total_size": len(raw_info)})
        + raw_info,
    )
    reader = FakeReader(peer_handshake + extension_handshake + metadata_response)
    writer = FakeWriter()

    async def fake_open_connection(host, port):
        assert (host, port) == ("192.0.2.2", 51413)
        return reader, writer

    monkeypatch.setattr("crawler.metadata.asyncio.open_connection", fake_open_connection)
    fetcher = MetadataFetcher(timeout_sec=1, peer_id=b"p" * 20)
    result = await fetcher.fetch("192.0.2.2", 51413, infohash)
    assert result == TorrentMetadata(infohash.hex(), "Example.1080p", 123)
    assert writer.closed
    assert writer.data[:68][28:48] == infohash
    assert writer.data[25] & 0x10

    offset = 68
    frames = []
    while offset < len(writer.data):
        length = struct.unpack("!I", writer.data[offset : offset + 4])[0]
        offset += 4
        frames.append(writer.data[offset : offset + length])
        offset += length
    assert len(frames) == 2
    assert frames[0][0] == 20 and frames[0][1] == 0
    assert frames[1][0] == 20 and frames[1][1] == 2
    request, consumed = bencode_decode_prefix(frames[1][2:])
    assert consumed == len(frames[1]) - 2
    assert request == {b"msg_type": 0, b"piece": 0}


def test_metadata_multi_file_size_and_infohash_validation():
    info = {
        b"name": b"Multi",
        b"files": [
            {b"length": 10, b"path": [b"one.bin"]},
            {b"length": 32, b"path": [b"two.bin"]},
        ],
    }
    raw = bencode_encode(info)
    infohash = hashlib.sha1(raw).digest()
    result = parse_info_dictionary(info, infohash, raw)
    assert result.size_bytes == 42
    with pytest.raises(MetadataError, match="infohash"):
        parse_info_dictionary(info, b"x" * 20, raw)


def test_tmdb_localization_and_people_fields():
    fields = extract_media_fields("movie", movie_details())
    assert fields["titles"] == {
        "en": "English title",
        "fr": "Titre français",
        "es": "English title",
        "de": "English title",
    }
    assert fields["descriptions"]["fr"] == "Résumé français"
    assert fields["descriptions"]["de"] == "English overview"
    assert fields["actors"] == [f"Actor {index}" for index in range(10)]
    assert fields["director"] == "A Director"
    assert fields["franchise"] == "Example collection"
    assert fields["imdb_id"] == "tt0042"

    tv_fields = extract_media_fields("tv", tv_details())
    assert tv_fields["director"] == "First Creator"
    assert tv_fields["release_date"] == "2023-03-01"


def test_tmdb_target_languages_are_configurable(monkeypatch):
    monkeypatch.setenv("TARGET_LANGS", "en,fr,it")
    fields = extract_media_fields("movie", movie_details())
    assert set(fields["titles"]) == {"en", "fr", "it"}
    assert fields["titles"]["it"] == "English title"
    monkeypatch.setenv("TARGET_LANGS", "en,invalid")
    with pytest.raises(ValueError, match="TARGET_LANGS"):
        extract_media_fields("movie", movie_details())


@pytest.mark.asyncio
async def test_tmdb_details_are_cached(monkeypatch, tmp_path):
    monkeypatch.delenv("BUCKET", raising=False)
    monkeypatch.delenv("S3_BUCKET", raising=False)
    client = TMDBClient(api_key="test-key", cache_dir=tmp_path)
    calls = []

    def fake_get(path, params):
        calls.append((path, params))
        return movie_details()

    monkeypatch.setattr(client, "_get_sync", fake_get)
    first = await client.get_details("movie", 42)
    second = await client.get_details("movie", 42)
    assert first == second == movie_details()
    assert calls == [("/3/movie/42", {"append_to_response": APPEND_TO_RESPONSE["movie"]})]
    assert "images" in APPEND_TO_RESPONSE["movie"]
    assert "images" in APPEND_TO_RESPONSE["tv"]
    digest = hashlib.sha256(APPEND_TO_RESPONSE["movie"].encode()).hexdigest()
    cache_file = tmp_path / CACHE_VERSION / digest / "movie_42.json"
    cached = json.loads(cache_file.read_text(encoding="utf-8"))
    assert cached["id"] == 42
    assert cached["images"] == movie_details()["images"]
    assert cached["videos"] == movie_details()["videos"]
    assert cached["recommendations"] == movie_details()["recommendations"]

    cached_client = TMDBClient(read_access_token="test-token", cache_dir=tmp_path)

    def unexpected_request(path, params):
        raise AssertionError("cache was not used")

    monkeypatch.setattr(cached_client, "_get_sync", unexpected_request)
    assert await cached_client.get_details("movie", 42) == movie_details()


@pytest.mark.asyncio
async def test_legacy_narrow_local_cache_is_refreshed(monkeypatch, tmp_path):
    monkeypatch.delenv("BUCKET", raising=False)
    monkeypatch.delenv("S3_BUCKET", raising=False)
    (tmp_path / "movie_42.json").write_text('{"id":42,"title":"narrow"}', encoding="utf-8")
    client = TMDBClient(api_key="test-key", cache_dir=tmp_path)
    calls = []

    def fake_get(path, params):
        calls.append((path, params))
        return movie_details()

    monkeypatch.setattr(client, "_get_sync", fake_get)
    result = await client.get_details("movie", 42)
    assert result["images"] == movie_details()["images"]
    assert calls == [("/3/movie/42", {"append_to_response": APPEND_TO_RESPONSE["movie"]})]


@pytest.mark.asyncio
async def test_appendage_change_uses_a_different_cache_entry(monkeypatch, tmp_path):
    monkeypatch.delenv("BUCKET", raising=False)
    monkeypatch.delenv("S3_BUCKET", raising=False)
    monkeypatch.delenv("TMDB_APPEND_TO_RESPONSE", raising=False)
    calls = []

    def fake_get(path, params):
        calls.append((path, params))
        return movie_details()

    client = TMDBClient(api_key="test-key", cache_dir=tmp_path)
    monkeypatch.setattr(client, "_get_sync", fake_get)
    await client.get_details("movie", 42)

    monkeypatch.setenv("TMDB_APPEND_TO_RESPONSE", "images")
    changed_client = TMDBClient(api_key="test-key", cache_dir=tmp_path)
    monkeypatch.setattr(changed_client, "_get_sync", fake_get)
    await changed_client.get_details("movie", 42)

    assert calls == [
        ("/3/movie/42", {"append_to_response": APPEND_TO_RESPONSE["movie"]}),
        ("/3/movie/42", {"append_to_response": "images"}),
    ]
    assert len(list(tmp_path.glob(f"{CACHE_VERSION}/*/movie_42.json"))) == 2


@pytest.mark.asyncio
async def test_tmdb_append_to_response_can_be_overridden(monkeypatch, tmp_path):
    monkeypatch.delenv("BUCKET", raising=False)
    monkeypatch.setenv("TMDB_APPEND_TO_RESPONSE", "images,translations")
    client = TMDBClient(api_key="test-key", cache_dir=tmp_path)
    calls = []

    def fake_get(path, params):
        calls.append((path, params))
        return movie_details()

    monkeypatch.setattr(client, "_get_sync", fake_get)
    await client.get_details("tv", 7)
    assert calls == [("/3/tv/7", {"append_to_response": "images,translations"})]

    monkeypatch.setenv("TMDB_APPEND_TO_RESPONSE", ",".join(f"field{index}" for index in range(21)))
    invalid_client = TMDBClient(api_key="test-key", cache_dir=tmp_path)
    with pytest.raises(TMDBError, match="1 to 20"):
        await invalid_client.get_details("tv", 7)


@pytest.mark.asyncio
async def test_tmdb_s3_cache_uses_canonical_key(monkeypatch):
    class FakeCacheS3:
        def __init__(self):
            self.objects = {}
            self.puts = []

        def get_object(self, *, Bucket, Key):
            assert Bucket == "media-bucket"
            if Key not in self.objects:
                raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
            return {"Body": io.BytesIO(self.objects[Key])}

        def put_object(self, **kwargs):
            self.puts.append(kwargs)
            self.objects[kwargs["Key"]] = kwargs["Body"]

    s3 = FakeCacheS3()
    s3.objects["cache/tmdb/movie_42.json"] = b'{"id":42,"title":"narrow legacy cache"}'
    client = TMDBClient(
        api_key="test-key",
        bucket="media-bucket",
        s3_client=s3,
    )
    calls = []

    def fake_get(path, params):
        calls.append(path)
        return movie_details()

    monkeypatch.setattr(client, "_get_sync", fake_get)
    await client.get_details("movie", 42)
    await client.get_details("movie", 42)
    assert calls == ["/3/movie/42"]
    digest = hashlib.sha256(APPEND_TO_RESPONSE["movie"].encode()).hexdigest()
    assert s3.puts[0]["Key"] == f"cache/tmdb/{CACHE_VERSION}/{digest}/movie_42.json"
    assert s3.puts[0]["ContentType"] == "application/json"
    assert s3.objects["cache/tmdb/movie_42.json"] == b'{"id":42,"title":"narrow legacy cache"}'


class FakeTMDB:
    def __init__(self):
        self.searches = []

    async def search(self, title, media_type, year):
        self.searches.append((title, media_type, year))
        return {"id": 7 if media_type == "tv" else 42}

    async def get_details(self, media_type, tmdb_id):
        return tv_details() if media_type == "tv" else movie_details()


class FakeEmbedder:
    def __init__(self):
        self.texts = []

    def embed(self, text):
        self.texts.append(text)
        return [1.0] + [0.0] * 255


class FakeS3:
    def __init__(self):
        self.objects = []

    def put_object(self, **kwargs):
        self.objects.append(kwargs)


@pytest.mark.asyncio
async def test_grouping_deduplication_parsing_and_snappy_output():
    fixed_now = datetime(2026, 2, 3, 4, 5, 6, tzinfo=timezone.utc)
    torrents = [
        TorrentMetadata("a" * 40, "Show.S01E02.1080p.WEB-DL-GRP", 100),
        TorrentMetadata("a" * 40, "Show.S01E02.1080p.WEB-DL-GRP", 100),
        TorrentMetadata("b" * 40, "Show.S01E02.1080p.WEB-DL-GRP", 100),
        TorrentMetadata("c" * 40, "Film.2024", 200),
    ]
    tmdb = FakeTMDB()
    embedder = FakeEmbedder()
    records = await build_media_records(
        torrents,
        tmdb_client=tmdb,
        embedder=embedder,
        now=fixed_now,
    )
    assert len(records) == 2
    assert len(embedder.texts) == 2
    tv = next(record for record in records if record["media_type"] == "tv")
    movie = next(record for record in records if record["media_type"] == "movie")
    assert tv["media_key"] == "tv:7"
    assert len(tv["torrents"]) == 2
    assert tv["torrents"][0]["season"] == 1
    assert tv["torrents"][0]["episode"] == 2
    assert tv["torrents"][0]["quality"] == "1080p"
    assert movie["media_key"] == "movie:42"
    assert len(movie["torrents"]) == 1
    assert all(len(record["embedding"]) == 256 for record in records)
    assert all(math.isclose(sum(value * value for value in record["embedding"]), 1.0) for record in records)

    s3 = FakeS3()
    key = write_output(records, bucket="raw-bucket", s3_client=s3, now=fixed_now)
    assert key == "raw/2026/02/03/20260203T040506000000Z.parquet"
    assert len(s3.objects) == 1
    body = s3.objects[0]["Body"]
    table = pq.read_table(pa.BufferReader(body))
    assert table.num_rows == 2
    parquet = pq.ParquetFile(pa.BufferReader(body))
    for row_group in range(parquet.metadata.num_row_groups):
        for column in range(parquet.metadata.num_columns):
            assert parquet.metadata.row_group(row_group).column(column).compression == "SNAPPY"
    assert write_output([], bucket=None, s3_client=s3, now=fixed_now) is None
    assert len(s3.objects) == 1


@pytest.mark.asyncio
async def test_embedding_failure_only_disables_that_records_vector():
    class TwoMediaTMDB:
        async def search(self, title, media_type, year):
            return {"id": 1 if title == "Film One" else 2}

        async def get_details(self, media_type, tmdb_id):
            return movie_details()

    class FailSecondEmbedder:
        def __init__(self):
            self.calls = 0

        def embed(self, text):
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError("Bedrock throttled")
            return [1.0] + [0.0] * 255

    records = await build_media_records(
        [
            TorrentMetadata("a" * 40, "Film.One.2024.1080p", 100),
            TorrentMetadata("b" * 40, "Film.Two.2024.1080p", 100),
        ],
        tmdb_client=TwoMediaTMDB(),
        embedder=FailSecondEmbedder(),
    )

    assert len(records) == 2
    assert len(records[0]["embedding"]) == 256
    assert records[1]["embedding"] is None
    assert records[1]["torrents"][0]["infohash"] == "b" * 40


@pytest.mark.asyncio
async def test_expired_processing_deadline_stops_before_more_network_calls():
    class UnexpectedTMDB:
        async def search(self, title, media_type, year):
            raise AssertionError("search should not be called")

    deadline = asyncio.get_running_loop().time() - 1
    records = await build_media_records(
        [TorrentMetadata("a" * 40, "Film.2024", 100)],
        tmdb_client=UnexpectedTMDB(),
        embedder=FakeEmbedder(),
        deadline=deadline,
    )
    assert records == []


def test_bedrock_embedding_request_and_normalization():
    class FakeBedrock:
        def __init__(self):
            self.request = None

        def invoke_model(self, **kwargs):
            self.request = kwargs
            return {"body": io.BytesIO(json.dumps({"embedding": [2.0] + [0.0] * 255}).encode())}

    client = FakeBedrock()
    vector = BedrockEmbedder(client=client).embed("x" * 9000)
    request = json.loads(client.request["body"])
    assert client.request["modelId"] == "amazon.titan-embed-text-v2:0"
    assert len(request["inputText"]) == 8000
    assert request["dimensions"] == 256
    assert request["normalize"] is True
    assert len(vector) == 256
    assert math.isclose(sum(value * value for value in vector), 1.0)


@pytest.mark.asyncio
async def test_handler_delay_handshake_and_empty_crawl(monkeypatch):
    class EmptyCrawler:
        async def crawl(self, callback):
            return []

    class EmptyFetcher:
        async def fetch_peer(self, peer):
            raise AssertionError("no peer should be fetched")

    async def unexpected_sleep(delay):
        raise AssertionError("Step Functions owns the delay")

    monkeypatch.setenv("DEFAULT_DELAY_SEC", "2")
    monkeypatch.setattr(handler_module.asyncio, "sleep", unexpected_sleep)
    result = await async_handler(
        {},
        crawler=EmptyCrawler(),
        metadata_fetcher=EmptyFetcher(),
    )
    assert result == {"status": "ok", "count": 0, "delay_sec": 2}
    override = await async_handler(
        {"delay_sec": 7},
        crawler=EmptyCrawler(),
        metadata_fetcher=EmptyFetcher(),
    )
    assert override == {"status": "ok", "count": 0, "delay_sec": 7}
    with pytest.raises(ValueError, match="integer"):
        await async_handler(
            {"delay_sec": 2.5},
            crawler=EmptyCrawler(),
            metadata_fetcher=EmptyFetcher(),
        )
    assert callable(handler_module.lambda_handler)
