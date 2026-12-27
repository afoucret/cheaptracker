from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
import ipaddress
import math
import os
import secrets
import socket
import struct
import time
from dataclasses import dataclass
from typing import Any, cast

BOOTSTRAP_NODES = (
    ("router.bittorrent.com", 6881),
    ("dht.transmissionbt.com", 6881),
    ("router.utorrent.com", 6881),
)
DEFAULT_CRAWL_DURATION_SEC = 90.0


class BencodeError(ValueError):
    pass


class DHTError(RuntimeError):
    pass


def bencode_encode(value: Any) -> bytes:
    if isinstance(value, bool):
        raise TypeError("booleans are not valid bencode values")
    if isinstance(value, int):
        return b"i" + str(value).encode("ascii") + b"e"
    if isinstance(value, str):
        value = value.encode("utf-8")
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        return str(len(raw)).encode("ascii") + b":" + raw
    if isinstance(value, (list, tuple)):
        return b"l" + b"".join(bencode_encode(item) for item in value) + b"e"
    if isinstance(value, Mapping):
        encoded_items = []
        for key, item in value.items():
            if isinstance(key, str):
                key = key.encode("utf-8")
            if not isinstance(key, (bytes, bytearray, memoryview)):
                raise TypeError("bencode dictionary keys must be strings or bytes")
            encoded_key = bytes(key)
            encoded_items.append((encoded_key, bencode_encode(item)))
        encoded_items.sort(key=lambda item: item[0])
        return b"d" + b"".join(
            str(len(key)).encode("ascii") + b":" + key + item
            for key, item in encoded_items
        ) + b"e"
    raise TypeError(f"unsupported bencode type: {type(value).__name__}")


def bencode_decode_prefix(data: bytes) -> tuple[Any, int]:
    raw = bytes(data)
    value, offset = _decode_value(raw, 0, 0)
    return value, offset


def bencode_decode(data: bytes) -> Any:
    value, offset = bencode_decode_prefix(data)
    if offset != len(data):
        raise BencodeError("trailing data after bencoded value")
    return value


def _decode_value(data: bytes, offset: int, depth: int) -> tuple[Any, int]:
    if depth > 100:
        raise BencodeError("bencode nesting is too deep")
    if offset >= len(data):
        raise BencodeError("unexpected end of bencoded data")
    marker = data[offset : offset + 1]
    if marker == b"i":
        end = data.find(b"e", offset + 1)
        if end < 0:
            raise BencodeError("unterminated integer")
        token = data[offset + 1 : end]
        digits = token[1:] if token.startswith(b"-") else token
        if not digits or not digits.isdigit():
            raise BencodeError("invalid integer")
        if (token.startswith(b"0") and token != b"0") or token.startswith(b"-0"):
            raise BencodeError("integer has leading zeroes")
        return int(token), end + 1
    if marker == b"l":
        values = []
        cursor = offset + 1
        while True:
            if cursor >= len(data):
                raise BencodeError("unterminated list")
            if data[cursor : cursor + 1] == b"e":
                return values, cursor + 1
            value, cursor = _decode_value(data, cursor, depth + 1)
            values.append(value)
    if marker == b"d":
        value = {}
        cursor = offset + 1
        while True:
            if cursor >= len(data):
                raise BencodeError("unterminated dictionary")
            if data[cursor : cursor + 1] == b"e":
                return value, cursor + 1
            key, cursor = _decode_value(data, cursor, depth + 1)
            if not isinstance(key, bytes):
                raise BencodeError("dictionary key is not a byte string")
            item, cursor = _decode_value(data, cursor, depth + 1)
            value[key] = item
    if marker.isdigit():
        colon = data.find(b":", offset)
        if colon < 0:
            raise BencodeError("invalid byte string")
        token = data[offset:colon]
        if not token.isdigit() or len(token) > 1 and token.startswith(b"0"):
            raise BencodeError("invalid byte string length")
        length = int(token)
        start = colon + 1
        end = start + length
        if end > len(data):
            raise BencodeError("truncated byte string")
        return data[start:end], end
    raise BencodeError("invalid bencode marker")


@dataclass(frozen=True, slots=True)
class Node:
    node_id: bytes
    host: str
    port: int


@dataclass(frozen=True, slots=True)
class PeerCandidate:
    infohash: bytes
    host: str
    port: int


def parse_compact_nodes(value: Any) -> list[Node]:
    if not isinstance(value, bytes) or len(value) % 26:
        return []
    nodes = []
    for offset in range(0, len(value), 26):
        node_id = value[offset : offset + 20]
        host = socket.inet_ntoa(value[offset + 20 : offset + 24])
        port = struct.unpack("!H", value[offset + 24 : offset + 26])[0]
        if port:
            nodes.append(Node(node_id, host, port))
    return nodes


def parse_compact_peers(infohash: bytes, value: Any) -> list[PeerCandidate]:
    if not isinstance(value, bytes) or len(value) % 6:
        return []
    peers = []
    for offset in range(0, len(value), 6):
        host = socket.inet_ntoa(value[offset : offset + 4])
        port = struct.unpack("!H", value[offset + 4 : offset + 6])[0]
        if port:
            peers.append(PeerCandidate(infohash, host, port))
    return peers


class DHTProtocol(asyncio.DatagramProtocol):
    def __init__(
        self,
        node_id: bytes,
        node_provider: Callable[[], list[Node]] | None = None,
    ) -> None:
        if len(node_id) != 20:
            raise ValueError("DHT node ID must contain exactly 20 bytes")
        self.node_id = node_id
        self.node_provider = node_provider or (lambda: [])
        self.transport: asyncio.DatagramTransport | None = None
        self._pending: dict[tuple[bytes, str, int], asyncio.Future[dict[bytes, Any]]] = {}
        self._closed = False

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = cast(asyncio.DatagramTransport, transport)

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            message = bencode_decode(data)
        except (BencodeError, TypeError, ValueError):
            return
        if not isinstance(message, dict):
            return
        message_type = message.get(b"y")
        transaction = message.get(b"t")
        if message_type in {b"r", b"e"} and isinstance(transaction, bytes):
            key = (transaction, addr[0], addr[1])
            future = self._pending.get(key)
            if future is not None and not future.done():
                if message_type == b"e":
                    future.set_exception(DHTError("remote DHT node returned an error"))
                else:
                    future.set_result(message)
            return
        if message_type == b"q":
            self._answer_query(message, addr)

    def error_received(self, exc: Exception) -> None:
        return

    def connection_lost(self, exc: Exception | None) -> None:
        self._fail_pending()

    async def send_query(
        self,
        host: str,
        port: int,
        method: str,
        arguments: Mapping[bytes, Any] | None = None,
        timeout_sec: float = 2.0,
    ) -> dict[bytes, Any]:
        if self._closed or self.transport is None:
            raise DHTError("DHT transport is not connected")
        transaction = secrets.token_bytes(4)
        key = (transaction, host, port)
        while key in self._pending:
            transaction = secrets.token_bytes(4)
            key = (transaction, host, port)
        args = {b"id": self.node_id}
        args.update(arguments or {})
        message = {
            b"t": transaction,
            b"y": b"q",
            b"q": method.encode("ascii"),
            b"a": args,
        }
        future = asyncio.get_running_loop().create_future()
        self._pending[key] = future
        try:
            self.transport.sendto(bencode_encode(message), (host, port))
            return await asyncio.wait_for(future, timeout_sec)
        finally:
            if self._pending.get(key) is future:
                self._pending.pop(key, None)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.transport is not None:
            self.transport.close()
        self._fail_pending()

    def _fail_pending(self) -> None:
        pending = list(self._pending.values())
        self._pending.clear()
        for future in pending:
            if not future.done():
                future.cancel()

    def _answer_query(self, message: dict[bytes, Any], addr: tuple[str, int]) -> None:
        if self.transport is None or self._closed:
            return
        transaction = message.get(b"t")
        method = message.get(b"q")
        arguments = message.get(b"a")
        if not isinstance(transaction, bytes) or not isinstance(arguments, dict):
            return
        response: dict[bytes, Any] = {b"t": transaction, b"y": b"r", b"r": {b"id": self.node_id}}
        if method == b"ping":
            pass
        elif method == b"find_node":
            target = arguments.get(b"target")
            nodes = self.node_provider() if isinstance(target, bytes) and len(target) == 20 else []
            response[b"r"][b"nodes"] = b"".join(
                node.node_id + socket.inet_aton(node.host) + struct.pack("!H", node.port)
                for node in nodes[:8]
                if len(node.node_id) == 20
            )
        elif method == b"get_peers":
            response[b"r"][b"token"] = secrets.token_bytes(4)
            response[b"r"][b"nodes"] = b""
        else:
            return
        try:
            self.transport.sendto(bencode_encode(response), addr)
        except (OSError, RuntimeError):
            return


PeerCallback = Callable[[PeerCandidate], Awaitable[Any | None]]


class DHTCrawler:
    def __init__(
        self,
        *,
        duration_sec: float | None = None,
        node_id: bytes | None = None,
        query_timeout_sec: float = 2.0,
        walk_timeout_sec: float = 12.0,
        peer_queue_size: int = 1024,
        infohash_queue_size: int = 128,
        walk_workers: int = 4,
        metadata_workers: int = 8,
        max_routing_nodes: int = 2048,
    ) -> None:
        self.duration_sec = float(
            duration_sec
            if duration_sec is not None
            else os.environ.get("CRAWL_DURATION_SEC", DEFAULT_CRAWL_DURATION_SEC)
        )
        if not math.isfinite(self.duration_sec) or self.duration_sec < 0:
            raise ValueError("duration_sec must be finite and nonnegative")
        self.node_id = node_id or secrets.token_bytes(20)
        if len(self.node_id) != 20:
            raise ValueError("node_id must contain exactly 20 bytes")
        self.query_timeout_sec = float(query_timeout_sec)
        self.walk_timeout_sec = float(walk_timeout_sec)
        if not math.isfinite(self.query_timeout_sec) or self.query_timeout_sec <= 0:
            raise ValueError("query_timeout_sec must be finite and positive")
        if not math.isfinite(self.walk_timeout_sec) or self.walk_timeout_sec <= 0:
            raise ValueError("walk_timeout_sec must be finite and positive")
        if peer_queue_size <= 0 or infohash_queue_size <= 0:
            raise ValueError("DHT queues must have positive bounds")
        self.walk_workers = max(1, int(walk_workers))
        self.metadata_workers = max(1, int(metadata_workers))
        self.max_routing_nodes = max(1, int(max_routing_nodes))
        self.peer_queue: asyncio.Queue[PeerCandidate] = asyncio.Queue(maxsize=peer_queue_size)
        self.infohash_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=infohash_queue_size)
        self.protocol: DHTProtocol | None = None
        self._nodes: dict[tuple[str, int], Node] = {}
        self._seen_peers: set[tuple[bytes, str, int]] = set()
        self._started = False

    async def crawl(self, peer_callback: PeerCallback) -> list[Any]:
        if self._started:
            raise RuntimeError("a DHTCrawler instance can only be run once")
        self._started = True
        if self.duration_sec == 0:
            return []
        loop = asyncio.get_running_loop()
        deadline = time.monotonic() + self.duration_sec
        protocol = DHTProtocol(self.node_id, self._routing_nodes)
        self.protocol = protocol
        transport, _ = await loop.create_datagram_endpoint(
            lambda: protocol,
            local_addr=("0.0.0.0", 0),
            family=socket.AF_INET,
        )
        del transport
        results: list[Any] = []
        workers = [
            asyncio.create_task(self._peer_worker(peer_callback, results))
            for _ in range(self.metadata_workers)
        ]
        walkers: list[asyncio.Task[None]] = []
        producer: asyncio.Task[None] | None = None
        try:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                try:
                    await asyncio.wait_for(self._bootstrap(), timeout=min(8.0, remaining))
                except asyncio.TimeoutError:
                    pass
            remaining = deadline - time.monotonic()
            if remaining > 0:
                producer = asyncio.create_task(self._infohash_producer())
                walkers = [
                    asyncio.create_task(self._walk_worker(deadline))
                    for _ in range(self.walk_workers)
                ]
                await asyncio.sleep(remaining)
        finally:
            tasks = ([producer] if producer is not None else []) + walkers
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            protocol.close()
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            if self.protocol is protocol:
                self.protocol = None
        return results

    async def _bootstrap(self) -> None:
        loop = asyncio.get_running_loop()

        async def resolve(host: str, port: int) -> list[tuple[str, int]]:
            try:
                addresses = await loop.getaddrinfo(
                    host,
                    port,
                    family=socket.AF_INET,
                    type=socket.SOCK_DGRAM,
                )
            except (OSError, socket.gaierror):
                return []
            return list({(item[4][0], item[4][1]) for item in addresses})

        resolved = await asyncio.gather(*(resolve(host, port) for host, port in BOOTSTRAP_NODES))

        async def query(address: tuple[str, int]) -> None:
            try:
                await self._find_node(address, secrets.token_bytes(20))
            except (DHTError, OSError, asyncio.TimeoutError):
                return

        await asyncio.gather(*(query(address) for group in resolved for address in group))

    async def _infohash_producer(self) -> None:
        while True:
            await self.infohash_queue.put(secrets.token_bytes(20))

    async def _walk_worker(self, deadline: float) -> None:
        while time.monotonic() < deadline:
            try:
                infohash = await asyncio.wait_for(
                    self.infohash_queue.get(),
                    timeout=max(0.001, deadline - time.monotonic()),
                )
            except asyncio.TimeoutError:
                return
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                await asyncio.wait_for(
                    self._random_walk(infohash),
                    timeout=min(self.walk_timeout_sec, remaining),
                )
            except (asyncio.TimeoutError, DHTError, OSError):
                continue
            finally:
                self.infohash_queue.task_done()

    async def _random_walk(self, infohash: bytes) -> None:
        visited: set[tuple[str, int]] = set()
        target = infohash
        for depth in range(8):
            candidates = self._closest_nodes(target, visited)[:3]
            if not candidates:
                return
            visited.update((node.host, node.port) for node in candidates)
            await asyncio.gather(
                *(self._find_node((node.host, node.port), target) for node in candidates),
                return_exceptions=True,
            )
            await asyncio.gather(
                *(self._get_peers(node, infohash) for node in candidates),
                return_exceptions=True,
            )
            if depth % 2:
                target = secrets.token_bytes(20)

    async def _find_node(self, address: tuple[str, int], target: bytes) -> dict[bytes, Any]:
        return await self._query(address, "find_node", {b"target": target})

    async def _get_peers(self, node: Node, infohash: bytes) -> dict[bytes, Any]:
        response = await self._query((node.host, node.port), "get_peers", {b"info_hash": infohash})
        values = response.get(b"values", [])
        if isinstance(values, list):
            for value in values:
                for peer in parse_compact_peers(infohash, value):
                    self._enqueue_peer(peer)
        return response

    async def _query(
        self,
        address: tuple[str, int],
        method: str,
        arguments: Mapping[bytes, Any],
    ) -> dict[bytes, Any]:
        if self.protocol is None:
            raise DHTError("DHT crawler is not running")
        message = await self.protocol.send_query(
            address[0],
            address[1],
            method,
            arguments,
            timeout_sec=self.query_timeout_sec,
        )
        response = message.get(b"r")
        if not isinstance(response, dict):
            raise DHTError("DHT response has no result dictionary")
        sender_id = response.get(b"id")
        if isinstance(sender_id, bytes) and len(sender_id) == 20:
            self._remember(Node(sender_id, address[0], address[1]))
        for node in parse_compact_nodes(response.get(b"nodes")):
            self._remember(node)
        return response

    def _remember(self, node: Node) -> None:
        if len(node.node_id) != 20 or not 0 < node.port < 65536:
            return
        try:
            ipaddress.ip_address(node.host)
        except ValueError:
            return
        key = (node.host, node.port)
        self._nodes[key] = node
        if len(self._nodes) > self.max_routing_nodes:
            oldest = next(iter(self._nodes))
            if oldest != key:
                self._nodes.pop(oldest, None)

    def _closest_nodes(
        self,
        target: bytes,
        excluded: set[tuple[str, int]],
    ) -> list[Node]:
        target_int = int.from_bytes(target, "big")
        candidates = [
            node
            for key, node in self._nodes.items()
            if key not in excluded
        ]
        return sorted(
            candidates,
            key=lambda node: int.from_bytes(node.node_id, "big") ^ target_int,
        )

    def _routing_nodes(self) -> list[Node]:
        return list(self._nodes.values())

    def _enqueue_peer(self, peer: PeerCandidate) -> None:
        key = (peer.infohash, peer.host, peer.port)
        if key in self._seen_peers or len(self._seen_peers) >= 50000:
            return
        self._seen_peers.add(key)
        try:
            self.peer_queue.put_nowait(peer)
        except asyncio.QueueFull:
            self._seen_peers.discard(key)

    async def _peer_worker(self, callback: PeerCallback, results: list[Any]) -> None:
        while True:
            peer = await self.peer_queue.get()
            try:
                result = await callback(peer)
                if result is not None:
                    results.append(result)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            finally:
                self.peer_queue.task_done()


DHTClient = DHTCrawler
