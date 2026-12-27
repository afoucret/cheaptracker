from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
import inspect
import io
import json
import math
import os
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from shared.parsing import build_embedding_text, parse_torrent_name
from shared.schema import media_key, media_record, torrent_record, write_parquet

from .dht import DHTCrawler
from .metadata import MetadataFetcher, TorrentMetadata
from .tmdb import TMDBClient, TMDBError, extract_media_fields

CRAWL_DURATION_SEC = 90.0
DEFAULT_DELAY_SEC = 120.0
EMBEDDING_MODEL_ID = "amazon.titan-embed-text-v2:0"
EMBEDDING_DIMENSIONS = 256
RESERVED_COMPLETION_SEC = 10.0
ENRICHMENT_ERRORS = (
    BotoCoreError,
    ClientError,
    TMDBError,
    OSError,
    ValueError,
    KeyError,
    TypeError,
    RuntimeError,
)


class BedrockEmbedder:
    def __init__(
        self,
        client: Any | None = None,
        *,
        region_name: str | None = None,
        model_id: str | None = None,
    ) -> None:
        self.client = client
        self.region_name = region_name
        self.model_id = model_id or os.environ.get("BEDROCK_MODEL_ID", EMBEDDING_MODEL_ID)

    def _client(self) -> Any:
        if self.client is None:
            import boto3
            from botocore.config import Config

            options = {"region_name": self.region_name} if self.region_name else {}
            self.client = boto3.client(
                "bedrock-runtime",
                config=Config(
                    connect_timeout=1,
                    read_timeout=8,
                    retries={"total_max_attempts": 1},
                ),
                **options,
            )
        return self.client

    def embed(self, text: str) -> list[float]:
        request = {
            "inputText": text[:8000],
            "dimensions": EMBEDDING_DIMENSIONS,
            "normalize": True,
        }
        response = self._client().invoke_model(
            modelId=self.model_id,
            contentType="application/json",
            accept="application/json",
            body=json.dumps(request, separators=(",", ":")).encode("utf-8"),
        )
        body = response["body"]
        raw = body.read() if hasattr(body, "read") else body
        payload = json.loads(raw)
        return normalize_embedding(payload.get("embedding"))


def normalize_embedding(values: Iterable[Any]) -> list[float]:
    try:
        vector = [float(value) for value in values]
    except (TypeError, ValueError) as exc:
        raise ValueError("Bedrock returned an invalid embedding") from exc
    if len(vector) != EMBEDDING_DIMENSIONS or not all(math.isfinite(value) for value in vector):
        raise ValueError(f"Bedrock embedding must contain {EMBEDDING_DIMENSIONS} finite values")
    norm = math.sqrt(math.fsum(value * value for value in vector))
    if norm == 0:
        raise ValueError("Bedrock returned a zero embedding")
    return [value / norm for value in vector]


def _utc(value: datetime | None) -> datetime:
    current = value or datetime.now(timezone.utc)
    if current.tzinfo is None:
        return current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc)


def _torrent_values(value: TorrentMetadata | Mapping[str, Any]) -> tuple[str, str, int]:
    if isinstance(value, TorrentMetadata):
        return value.infohash, value.name, value.size_bytes
    infohash = value.get("infohash")
    if isinstance(infohash, bytes):
        infohash = infohash.hex()
    name = value.get("name")
    size = value.get("size_bytes")
    if not isinstance(infohash, str) or not isinstance(name, str):
        raise ValueError("invalid torrent metadata")
    return infohash, name, int(size)


async def _generate_embedding(embedder: Any, record: Mapping[str, Any]) -> list[float]:
    text = build_embedding_text(record)
    method = embedder.embed if hasattr(embedder, "embed") else embedder
    result = await asyncio.to_thread(method, text)
    if inspect.isawaitable(result):
        result = await result
    return normalize_embedding(result)


async def _before_deadline(awaitable: Any, deadline: float | None) -> Any:
    if deadline is None:
        return await awaitable
    remaining = deadline - asyncio.get_running_loop().time()
    if remaining <= 0:
        close = getattr(awaitable, "close", None)
        if close is not None:
            close()
        raise asyncio.TimeoutError
    return await asyncio.wait_for(awaitable, timeout=remaining)


async def build_media_records(
    torrents: Iterable[TorrentMetadata | Mapping[str, Any]],
    *,
    tmdb_client: Any,
    embedder: Any,
    now: datetime | None = None,
    deadline: float | None = None,
) -> list[dict[str, Any]]:
    current = _utc(now)
    groups: dict[str, dict[str, Any]] = {}
    searches: dict[tuple[str, str, int | None], Mapping[str, Any] | None] = {}
    seen_infohashes: set[str] = set()
    for item in torrents:
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            break
        try:
            infohash, name, size_bytes = _torrent_values(item)
            infohash = infohash.strip().lower()
            if infohash in seen_infohashes:
                continue
            seen_infohashes.add(infohash)
            parsed = parse_torrent_name(name)
            media_type = (
                "tv"
                if parsed.get("season") is not None or parsed.get("episode") is not None
                else "movie"
            )
            torrent = torrent_record(
                infohash=infohash,
                name=name,
                size_bytes=size_bytes,
                season=parsed.get("season"),
                episode=parsed.get("episode"),
                quality=parsed.get("quality"),
                created_at=current,
            )
        except (TypeError, ValueError):
            continue
        title = str(parsed.get("title") or "").strip()
        if not title:
            continue
        year = parsed.get("year")
        search_key = (media_type, title.casefold(), year)
        try:
            if search_key not in searches:
                searches[search_key] = await _before_deadline(
                    tmdb_client.search(title, media_type, year), deadline
                )
            search_result = searches[search_key]
            if search_result is None:
                continue
            tmdb_id = int(search_result["id"])
            if tmdb_id <= 0:
                continue
            key = media_key(media_type, tmdb_id)
            if key not in groups:
                details = await _before_deadline(
                    tmdb_client.get_details(media_type, tmdb_id), deadline
                )
                groups[key] = {
                    "media_type": media_type,
                    "tmdb_id": tmdb_id,
                    "details": details,
                    "torrents": {},
                }
            groups[key]["torrents"][infohash] = torrent
        except asyncio.TimeoutError:
            break
        except ENRICHMENT_ERRORS:
            continue
    records = []
    for group in groups.values():
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            break
        media_type = group["media_type"]
        tmdb_id = group["tmdb_id"]
        fields = extract_media_fields(media_type, group["details"])
        torrents_for_media = sorted(
            group["torrents"].values(),
            key=lambda torrent: torrent["infohash"],
        )
        base = media_record(
            media_type=media_type,
            tmdb_id=tmdb_id,
            torrents=torrents_for_media,
            updated_at=current,
            **fields,
        )
        timed_out = False
        try:
            embedding = await _before_deadline(
                _generate_embedding(embedder, base), deadline
            )
        except asyncio.TimeoutError:
            embedding = None
            timed_out = True
        except ENRICHMENT_ERRORS:
            embedding = None
        records.append(
            media_record(
                media_type=media_type,
                tmdb_id=tmdb_id,
                embedding=embedding,
                torrents=torrents_for_media,
                updated_at=current,
                **fields,
            )
        )
        if timed_out:
            break
    return records


def write_output(
    records: Iterable[Mapping[str, Any]],
    *,
    bucket: str | None,
    s3_client: Any | None = None,
    now: datetime | None = None,
) -> str | None:
    materialized = list(records)
    if not materialized:
        return None
    if not bucket:
        raise RuntimeError("BUCKET or S3_BUCKET must be configured")
    current = _utc(now)
    buffer = io.BytesIO()
    write_parquet(materialized, buffer)
    timestamp = current.strftime("%Y%m%dT%H%M%S%fZ")
    key = f"raw/{current:%Y/%m/%d}/{timestamp}.parquet"
    if s3_client is None:
        import boto3

        s3_client = boto3.client("s3")
    s3_client.put_object(
        Bucket=bucket,
        Key=key,
        Body=buffer.getvalue(),
        ContentType="application/octet-stream",
    )
    return key


def _nonnegative_number(value: Any, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a number") from exc
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{name} must be finite and nonnegative")
    return number


def _delay(event: Mapping[str, Any]) -> int:
    value = event.get("delay_sec", os.environ.get("DEFAULT_DELAY_SEC", DEFAULT_DELAY_SEC))
    number = _nonnegative_number(value, "delay_sec")
    if not number.is_integer() or number > 86400:
        raise ValueError("delay_sec must be an integer between 0 and 86400")
    return int(number)


def _output_bucket(explicit: str | None) -> str | None:
    if explicit:
        return explicit
    for name in ("BUCKET", "RAW_BUCKET", "RAW_BUCKET_NAME", "S3_BUCKET", "BUCKET_NAME"):
        value = os.environ.get(name)
        if value:
            return value
    return None


def _processing_deadline(context: Any | None) -> float:
    remaining = 180.0
    if context is not None and hasattr(context, "get_remaining_time_in_millis"):
        remaining = float(context.get_remaining_time_in_millis()) / 1000.0
    return asyncio.get_running_loop().time() + max(0.001, remaining - RESERVED_COMPLETION_SEC)


async def async_handler(
    event: Mapping[str, Any] | None,
    context: Any | None = None,
    *,
    crawler: Any | None = None,
    metadata_fetcher: Any | None = None,
    tmdb_client: Any | None = None,
    embedder: Any | None = None,
    s3_client: Any | None = None,
    output_bucket: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    deadline = _processing_deadline(context)
    event = event or {}
    delay_sec = _delay(event)
    if crawler is None:
        duration = _nonnegative_number(
            os.environ.get("CRAWL_DURATION_SEC", CRAWL_DURATION_SEC),
            "CRAWL_DURATION_SEC",
        )
        crawler = DHTCrawler(duration_sec=duration)
    fetcher = metadata_fetcher or MetadataFetcher()
    discovered = await crawler.crawl(fetcher.fetch_peer)
    bucket = _output_bucket(output_bucket)
    records: list[dict[str, Any]] = []
    if discovered:
        tmdb = tmdb_client or TMDBClient(bucket=bucket, s3_client=s3_client)
        embedding = embedder or BedrockEmbedder()
        records = await build_media_records(
            discovered,
            tmdb_client=tmdb,
            embedder=embedding,
            now=now,
            deadline=deadline,
        )
    write_output(
        records,
        bucket=bucket,
        s3_client=s3_client,
        now=now,
    )
    return {"status": "ok", "count": len(records), "delay_sec": delay_sec}


def lambda_handler(
    event: Mapping[str, Any] | None,
    context: Any | None = None,
) -> dict[str, Any]:
    return asyncio.run(async_handler(event, context))


def handler(
    event: Mapping[str, Any] | None,
    context: Any | None = None,
) -> dict[str, Any]:
    return lambda_handler(event, context)
