from __future__ import annotations

import asyncio
import hashlib
import math
import secrets
import struct
from dataclasses import dataclass
from typing import Any, Mapping

from .dht import PeerCandidate, bencode_decode, bencode_decode_prefix, bencode_encode

PROTOCOL_NAME = b"BitTorrent protocol"
EXTENSION_PROTOCOL_ID = 20
EXTENSION_HANDSHAKE_ID = 0
LOCAL_METADATA_ID = 1
METADATA_PIECE_SIZE = 16 * 1024
MAX_INT64 = 2**63 - 1


class MetadataError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class TorrentMetadata:
    infohash: str
    name: str
    size_bytes: int


def _infohash_bytes(value: str | bytes) -> bytes:
    if isinstance(value, str):
        try:
            raw = bytes.fromhex(value)
        except ValueError as exc:
            raise MetadataError("infohash must be hexadecimal") from exc
    else:
        raw = value
    if len(raw) != 20:
        raise MetadataError("infohash must contain exactly 20 bytes")
    return raw


def _handshake(infohash: bytes, peer_id: bytes) -> bytes:
    reserved = bytearray(8)
    reserved[5] |= 0x10
    return (
        bytes([len(PROTOCOL_NAME)])
        + PROTOCOL_NAME
        + bytes(reserved)
        + infohash
        + peer_id
    )


def _wire_message(message_id: int, payload: bytes = b"") -> bytes:
    body = bytes([message_id]) + payload
    return struct.pack("!I", len(body)) + body


def _extension_message(extension_id: int, message: Mapping[bytes, Any], suffix: bytes = b"") -> bytes:
    return _wire_message(
        EXTENSION_PROTOCOL_ID,
        bytes([extension_id]) + bencode_encode(message) + suffix,
    )


def parse_info_dictionary(
    info: Mapping[bytes, Any],
    infohash: str | bytes,
    raw_info: bytes | None = None,
) -> TorrentMetadata:
    expected = _infohash_bytes(infohash)
    raw = bencode_encode(info) if raw_info is None else raw_info
    if hashlib.sha1(raw).digest() != expected:
        raise MetadataError("metadata infohash does not match the info dictionary")
    if not isinstance(info, dict):
        raise MetadataError("metadata root is not a dictionary")
    name_value = info.get(b"name.utf-8") or info.get(b"name")
    if not isinstance(name_value, bytes):
        raise MetadataError("metadata has no valid name")
    try:
        name = name_value.decode("utf-8").strip()
    except UnicodeDecodeError:
        name = name_value.decode("utf-8", errors="replace").strip()
    if not name:
        raise MetadataError("metadata name is empty")
    length = info.get(b"length")
    if isinstance(length, int) and not isinstance(length, bool) and length >= 0:
        total_length = length
    else:
        files = info.get(b"files")
        if not isinstance(files, list) or not files:
            raise MetadataError("metadata has neither length nor files")
        total_length = 0
        for file_entry in files:
            if not isinstance(file_entry, dict):
                raise MetadataError("metadata contains an invalid file entry")
            file_length = file_entry.get(b"length")
            if (
                not isinstance(file_length, int)
                or isinstance(file_length, bool)
                or file_length < 0
            ):
                raise MetadataError("metadata contains an invalid file length")
            total_length += file_length
    if total_length > MAX_INT64:
        raise MetadataError("torrent size exceeds the output schema")
    return TorrentMetadata(expected.hex(), name, total_length)


class MetadataFetcher:
    def __init__(
        self,
        *,
        timeout_sec: float = 8.0,
        peer_id: bytes | None = None,
        max_metadata_size: int = 4 * 1024 * 1024,
        max_message_size: int = 2 * 1024 * 1024,
    ) -> None:
        if not math.isfinite(timeout_sec) or timeout_sec <= 0:
            raise ValueError("timeout_sec must be finite and positive")
        self.timeout_sec = float(timeout_sec)
        self.peer_id = peer_id or b"-CT0001-" + secrets.token_bytes(12)
        if len(self.peer_id) != 20:
            raise ValueError("peer_id must contain exactly 20 bytes")
        self.max_metadata_size = int(max_metadata_size)
        self.max_message_size = int(max_message_size)
        if self.max_metadata_size <= 0 or self.max_message_size <= 0:
            raise ValueError("metadata and message size limits must be positive")

    async def fetch_peer(self, peer: PeerCandidate) -> TorrentMetadata:
        return await self.fetch(peer.host, peer.port, peer.infohash)

    async def fetch(
        self,
        host: str,
        port: int,
        infohash: str | bytes,
    ) -> TorrentMetadata:
        expected = _infohash_bytes(infohash)
        try:
            return await asyncio.wait_for(
                self._fetch(host, int(port), expected),
                timeout=self.timeout_sec,
            )
        except asyncio.TimeoutError:
            raise MetadataError("metadata fetch timed out") from None
        except MetadataError:
            raise
        except (OSError, asyncio.IncompleteReadError, ValueError, TypeError) as exc:
            raise MetadataError("metadata peer returned an invalid response") from exc

    async def _fetch(self, host: str, port: int, infohash: bytes) -> TorrentMetadata:
        reader, writer = await asyncio.open_connection(host, port)
        try:
            writer.write(_handshake(infohash, self.peer_id))
            await writer.drain()
            handshake = await reader.readexactly(68)
            self._validate_handshake(handshake, infohash)
            writer.write(
                _extension_message(
                    EXTENSION_HANDSHAKE_ID,
                    {
                        b"m": {b"ut_metadata": LOCAL_METADATA_ID},
                        b"v": b"cheaptracker 1.0",
                        b"reqq": 64,
                    },
                )
            )
            await writer.drain()
            peer_metadata_id, metadata_size = await self._read_extension_handshake(reader)
            pieces: dict[int, bytes] = {}
            total_size = metadata_size
            piece = 0
            piece_count = 1
            while piece < piece_count:
                writer.write(
                    _extension_message(
                        peer_metadata_id,
                        {b"msg_type": 0, b"piece": piece},
                    )
                )
                await writer.drain()
                response_piece, response_size, data = await self._read_metadata_piece(
                    reader,
                    piece,
                )
                if response_piece != piece:
                    raise MetadataError("metadata response piece is out of order")
                if total_size is None:
                    total_size = response_size
                elif response_size != total_size:
                    raise MetadataError("metadata size changed during transfer")
                if not 0 < total_size <= self.max_metadata_size:
                    raise MetadataError("metadata size is invalid")
                piece_count = (total_size + METADATA_PIECE_SIZE - 1) // METADATA_PIECE_SIZE
                expected_length = min(
                    METADATA_PIECE_SIZE,
                    total_size - piece * METADATA_PIECE_SIZE,
                )
                if len(data) != expected_length:
                    raise MetadataError("metadata piece has an invalid length")
                pieces[piece] = data
                piece += 1
            if total_size is None:
                raise MetadataError("peer did not provide a metadata size")
            raw_info = b"".join(pieces[index] for index in range(piece_count))
            if len(raw_info) != total_size:
                raise MetadataError("metadata is incomplete")
            try:
                info = bencode_decode(raw_info)
            except ValueError as exc:
                raise MetadataError("metadata is not valid bencode") from exc
            if not isinstance(info, dict):
                raise MetadataError("metadata root is not a dictionary")
            return parse_info_dictionary(info, infohash, raw_info)
        finally:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            except (OSError, RuntimeError, asyncio.TimeoutError):
                pass

    @staticmethod
    def _validate_handshake(handshake: bytes, infohash: bytes) -> None:
        if len(handshake) != 68 or handshake[0] != 19 or handshake[1:20] != PROTOCOL_NAME:
            raise MetadataError("invalid BitTorrent handshake")
        if not handshake[25] & 0x10:
            raise MetadataError("peer does not support extension messages")
        if handshake[28:48] != infohash:
            raise MetadataError("peer handshake returned a different infohash")

    async def _read_message(self, reader: asyncio.StreamReader) -> tuple[int, bytes] | None:
        header = await reader.readexactly(4)
        length = struct.unpack("!I", header)[0]
        if length == 0:
            return None
        if length > self.max_message_size:
            raise MetadataError("peer message is too large")
        payload = await reader.readexactly(length)
        return payload[0], payload[1:]

    async def _read_extension_handshake(
        self,
        reader: asyncio.StreamReader,
    ) -> tuple[int, int | None]:
        for _ in range(32):
            message = await self._read_message(reader)
            if message is None:
                continue
            message_id, payload = message
            if message_id != EXTENSION_PROTOCOL_ID or not payload or payload[0] != 0:
                continue
            try:
                handshake, consumed = bencode_decode_prefix(payload[1:])
            except ValueError as exc:
                raise MetadataError("invalid extension handshake") from exc
            if consumed != len(payload) - 1 or not isinstance(handshake, dict):
                raise MetadataError("invalid extension handshake")
            supported = handshake.get(b"m")
            metadata_id = supported.get(b"ut_metadata") if isinstance(supported, dict) else None
            if (
                not isinstance(metadata_id, int)
                or isinstance(metadata_id, bool)
                or not 0 < metadata_id < 256
            ):
                raise MetadataError("peer does not support ut_metadata")
            metadata_size = handshake.get(b"metadata_size")
            if not isinstance(metadata_size, int) or isinstance(metadata_size, bool):
                metadata_size = None
            return metadata_id, metadata_size
        raise MetadataError("peer did not send an extension handshake")

    async def _read_metadata_piece(
        self,
        reader: asyncio.StreamReader,
        requested_piece: int,
    ) -> tuple[int, int, bytes]:
        for _ in range(32):
            message = await self._read_message(reader)
            if message is None:
                continue
            message_id, payload = message
            if message_id != EXTENSION_PROTOCOL_ID or not payload:
                continue
            if payload[0] != LOCAL_METADATA_ID:
                continue
            try:
                header, consumed = bencode_decode_prefix(payload[1:])
            except ValueError as exc:
                raise MetadataError("invalid ut_metadata response") from exc
            if not isinstance(header, dict):
                raise MetadataError("invalid ut_metadata response")
            message_type = header.get(b"msg_type")
            if message_type == 2:
                raise MetadataError("peer rejected the metadata request")
            if message_type != 1:
                continue
            piece = header.get(b"piece")
            total_size = header.get(b"total_size")
            if (
                not isinstance(piece, int)
                or isinstance(piece, bool)
                or not isinstance(total_size, int)
                or isinstance(total_size, bool)
            ):
                raise MetadataError("invalid ut_metadata header")
            return piece, total_size, payload[1 + consumed :]
        raise MetadataError("peer did not send the requested metadata piece")


async def fetch_metadata(
    host: str,
    port: int,
    infohash: str | bytes,
    *,
    timeout_sec: float = 8.0,
) -> TorrentMetadata:
    fetcher = MetadataFetcher(timeout_sec=timeout_sec)
    return await fetcher.fetch(host, port, infohash)
