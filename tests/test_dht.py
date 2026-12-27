from __future__ import annotations

import asyncio
import socket
import struct

import pytest

from crawler.dht import (
    BencodeError,
    DHTCrawler,
    DHTProtocol,
    bencode_decode,
    bencode_encode,
    parse_compact_nodes,
    parse_compact_peers,
)


def test_bencode_round_trip_and_canonical_dictionary_order():
    value = {
        b"z": [1, b"two"],
        b"a": {b"nested": True},
    }
    with pytest.raises(TypeError):
        bencode_encode(value)
    value[b"a"][b"nested"] = b"yes"
    encoded = bencode_encode(value)
    assert encoded == b"d1:ad6:nested3:yese1:zli1e3:twoee"
    assert bencode_decode(encoded) == value
    assert bencode_encode({"b": 1, "a": 2}) == b"d1:ai2e1:bi1ee"


@pytest.mark.parametrize(
    "payload",
    [
        b"i+1e",
        b"i 1e",
        b"i01e",
        b"i-0e",
        b"3:ab",
        b"d1:ai1e",
        b"li1e",
    ],
)
def test_bencode_rejects_malformed_values(payload):
    with pytest.raises(BencodeError):
        bencode_decode(payload)


def test_bencode_rejects_trailing_data():
    with pytest.raises(BencodeError, match="trailing"):
        bencode_decode(b"i1ei2e")


def test_compact_node_and_peer_parsing():
    node_id = bytes(range(20))
    compact_node = node_id + socket.inet_aton("192.0.2.10") + struct.pack("!H", 6881)
    nodes = parse_compact_nodes(compact_node)
    assert len(nodes) == 1
    assert nodes[0].node_id == node_id
    assert (nodes[0].host, nodes[0].port) == ("192.0.2.10", 6881)

    infohash = b"h" * 20
    compact_peer = socket.inet_aton("198.51.100.4") + struct.pack("!H", 51413)
    peers = parse_compact_peers(infohash, compact_peer)
    assert len(peers) == 1
    assert peers[0].infohash == infohash
    assert (peers[0].host, peers[0].port) == ("198.51.100.4", 51413)
    assert parse_compact_peers(infohash, b"bad") == []


class FakeTransport:
    def __init__(self):
        self.sent = []
        self.closed = False

    def sendto(self, data, address):
        self.sent.append((data, address))

    def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_krpc_query_matches_transaction_and_closes_cleanly():
    protocol = DHTProtocol(b"n" * 20)
    transport = FakeTransport()
    protocol.connection_made(transport)
    task = asyncio.create_task(
        protocol.send_query("192.0.2.1", 6881, "ping", timeout_sec=1)
    )
    await asyncio.sleep(0)
    assert len(transport.sent) == 1
    query, address = transport.sent[0]
    decoded = bencode_decode(query)
    assert decoded[b"q"] == b"ping"
    assert decoded[b"a"][b"id"] == b"n" * 20
    assert address == ("192.0.2.1", 6881)
    response = {
        b"t": decoded[b"t"],
        b"y": b"r",
        b"r": {b"id": b"r" * 20},
    }
    protocol.datagram_received(bencode_encode(response), ("192.0.2.2", 6881))
    await asyncio.sleep(0)
    assert not task.done()
    protocol.datagram_received(bencode_encode(response), address)
    result = await task
    assert result[b"r"][b"id"] == b"r" * 20
    assert protocol._pending == {}
    protocol.close()
    assert transport.closed


@pytest.mark.asyncio
async def test_crawler_uses_random_node_ids_and_bounded_queues():
    first = DHTCrawler(duration_sec=0, peer_queue_size=3, infohash_queue_size=2)
    second = DHTCrawler(duration_sec=0, peer_queue_size=3, infohash_queue_size=2)
    assert len(first.node_id) == 20
    assert len(second.node_id) == 20
    assert first.node_id != second.node_id
    assert first.peer_queue.maxsize == 3
    assert first.infohash_queue.maxsize == 2
    assert await first.crawl(lambda peer: None) == []
