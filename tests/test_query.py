from __future__ import annotations

import io
import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("duckdb")
pytest.importorskip("pyarrow")

import duckdb

from query.auth import TokenService
import query.handler as handler_module
from query.handler import handler
import query.search as search_module
from query.search import BedrockEmbedder, Storage, get_tv_episode_torrents, search, validate_params
from shared.schema import (
    EMBEDDING_DIMENSIONS,
    media_record,
    torrent_record,
    write_parquet,
)

UPDATED_AT = datetime(2024, 1, 1, tzinfo=UTC)


def storage(root: Path) -> Storage:
    return Storage(
        catalog=str(root / "media" / "catalog.parquet"),
        raw_pattern=str(root / "raw" / "**" / "*.parquet"),
    )


def torrent(identifier: int, name: str, season: int | None = None, episode: int | None = None) -> dict:
    return torrent_record(
        infohash=f"{identifier:040x}",
        name=name,
        size_bytes=1000 + identifier,
        season=season,
        episode=episode,
        created_at=UPDATED_AT,
    )


def media(
    identifier: int,
    title: str,
    *,
    media_type: str = "movie",
    titles: dict[str, str] | None = None,
    descriptions: dict[str, str] | None = None,
    torrents: list[dict] | None = None,
    embedding: list[float] | None = None,
    popularity: float = 0,
    rating: float = 8,
    votes: int = 100,
    release_date: str = "2024-01-01",
    actors: list[str] | None = None,
    director: str | None = None,
    franchise: str | None = None,
    genres: list[str] | None = None,
) -> dict:
    return media_record(
        media_type=media_type,
        tmdb_id=identifier,
        imdb_id=f"tt{identifier:07d}",
        titles=titles or {"en": title},
        descriptions=descriptions or {"en": f"{title} description"},
        actors=actors or [],
        director=director,
        franchise=franchise,
        genres=genres or [],
        popularity=popularity,
        vote_average=rating,
        vote_count=votes,
        release_date=release_date,
        embedding=embedding,
        torrents=torrents or [],
        updated_at=UPDATED_AT,
    )


def write(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_parquet(records, path)


def test_season_episode_filter_returns_only_matching_nested_torrents(tmp_path: Path) -> None:
    write(
        tmp_path / "raw" / "tv.parquet",
        [
            media(
                1,
                "Example",
                media_type="tv",
                titles={"en": "Example", "fr": "Exemple"},
                descriptions={"en": "English", "fr": "Francais"},
                torrents=[
                    torrent(1, "S01E02", 1, 2),
                    torrent(2, "Season 1", 1, None),
                    torrent(3, "S01E03", 1, 3),
                    torrent(4, "S02E02", 2, 2),
                ],
            )
        ],
    )

    results = search(
        {"type": "tv", "season": "1", "episode": "2", "lang": "fr"},
        storage=storage(tmp_path),
    )

    assert len(results) == 1
    assert results[0]["title"] == "Exemple"
    assert results[0]["description"] == "Francais"
    assert [(item["season"], item["episode"]) for item in results[0]["torrents"]] == [(1, 2), (1, None)]


def test_new_raw_files_are_visible_without_recreating_the_engine(tmp_path: Path) -> None:
    from query.search import SearchEngine

    write(tmp_path / "media" / "catalog.parquet", [media(1, "Catalog")])
    engine = SearchEngine(storage=storage(tmp_path))
    assert [result["title"] for result in engine.search({"mode": "text"})] == ["Catalog"]

    write(tmp_path / "raw" / "new.parquet", [media(2, "Raw")])
    results = engine.search({"mode": "text", "sort_by": "popularity"})

    assert {result["title"] for result in results} == {"Catalog", "Raw"}


def test_catalog_and_raw_rows_are_merged_before_ranking(tmp_path: Path) -> None:
    old = media(1, "Old title", torrents=[torrent(1, "old duplicate")])
    new = media(
        1,
        "New title",
        torrents=[torrent(1, "new duplicate"), torrent(2, "raw only")],
        popularity=20,
    )
    new["updated_at"] = datetime(2025, 1, 1, tzinfo=UTC)
    new["torrents"][0]["created_at"] = datetime(2025, 1, 1, tzinfo=UTC)
    write(tmp_path / "media" / "catalog.parquet", [old])
    write(tmp_path / "raw" / "new.parquet", [new])

    results = search({"q": "New title", "mode": "text"}, storage=storage(tmp_path))

    assert len(results) == 1
    assert results[0]["title"] == "New title"
    assert results[0]["popularity"] == 20
    torrents = {item["infohash"]: item for item in results[0]["torrents"]}
    assert set(torrents) == {f"{1:040x}", f"{2:040x}"}
    assert torrents[f"{1:040x}"]["name"] == "new duplicate"


def test_s3_query_relists_when_compaction_removes_a_raw_file(tmp_path: Path, monkeypatch) -> None:
    catalog = tmp_path / "catalog.parquet"
    write(catalog, [media(1, "Catalog")])
    missing = tmp_path / "deleted-raw.parquet"
    configuration = Storage(
        catalog="s3://bucket/media/catalog.parquet",
        raw_pattern="s3://bucket/raw/",
        bucket="bucket",
    )
    batches = iter([[str(catalog), str(missing)], [str(catalog)]])
    monkeypatch.setattr(search_module, "_inputs", lambda storage: next(batches))
    monkeypatch.setattr(search_module, "_connect", lambda storage: duckdb.connect())

    results = search({"mode": "text"}, storage=configuration)

    assert [result["title"] for result in results] == ["Catalog"]


@pytest.mark.parametrize(
    "params",
    [
        {"q": "The Matrxi", "mode": "text"},
        {"q": "hacker story", "mode": "text"},
        {"q": "Matrix.1080p", "mode": "text"},
        {"actor": "Keanu Reevs"},
        {"director": "Lana Wachowsky"},
        {"franchise": "Matrix Univers"},
        {"genre": "science"},
    ],
)
def test_text_and_typo_tolerant_filters(tmp_path: Path, params: dict[str, str]) -> None:
    write(
        tmp_path / "media" / "catalog.parquet",
        [
            media(
                1,
                "The Matrix",
                titles={"en": "The Matrix", "fr": "Matrice"},
                descriptions={"en": "A hacker story", "fr": "Un pirate"},
                actors=["Keanu Reeves"],
                director="Lana Wachowski",
                franchise="Matrix Universe",
                genres=["Science Fiction"],
                torrents=[torrent(1, "Matrix.1080p")],
            )
        ],
    )

    results = search(params, storage=storage(tmp_path))

    assert len(results) == 1
    assert results[0]["media_key"] == "movie:1"


def test_like_wildcards_in_user_input_are_matched_literally(tmp_path: Path) -> None:
    write(
        tmp_path / "media" / "catalog.parquet",
        [media(1, "The Matrix"), media(2, "100%_Real!")],
    )
    configuration = storage(tmp_path)

    for query in ("%", "_", "!"):
        results = search({"q": query, "mode": "text"}, storage=configuration)
        assert [result["media_key"] for result in results] == ["movie:2"]


def test_vector_and_hybrid_search_use_cosine_and_keep_text_matches(tmp_path: Path) -> None:
    first = [1.0] + [0.0] * (EMBEDDING_DIMENSIONS - 1)
    second = [0.0, 1.0] + [0.0] * (EMBEDDING_DIMENSIONS - 2)
    write(
        tmp_path / "media" / "catalog.parquet",
        [
            media(1, "Alpha", embedding=first),
            media(2, "Beta", embedding=second),
            media(3, "Gamma"),
        ],
    )
    calls: list[str] = []

    def embed(text: str) -> list[float]:
        calls.append(text)
        return [2.0] + [0.0] * (EMBEDDING_DIMENSIONS - 1)

    vector_results = search({"q": "semantic", "mode": "vector"}, storage=storage(tmp_path), embedder=embed)
    assert [result["title"] for result in vector_results] == ["Alpha", "Beta"]
    assert vector_results[0]["base_score"] == pytest.approx(1.0)
    assert vector_results[1]["base_score"] == pytest.approx(0.0)

    hybrid_results = search({"q": "Gamma", "mode": "hybrid"}, storage=storage(tmp_path), embedder=embed)
    assert hybrid_results[0]["title"] == "Gamma"
    assert calls == ["semantic", "Gamma"]


def test_relevance_has_gentle_popularity_boost(tmp_path: Path) -> None:
    write(tmp_path / "media" / "catalog.parquet", [media(1, "Popular", popularity=99)])

    result = search({"q": "Popular", "mode": "text"}, storage=storage(tmp_path))[0]

    assert result["base_score"] == pytest.approx(1.0)
    assert result["score"] == pytest.approx(1.3)


def test_sorting_filtering_and_result_bounds(tmp_path: Path) -> None:
    write(
        tmp_path / "media" / "catalog.parquet",
        [
            media(1, "One", popularity=5, rating=7, votes=50, release_date="2023-01-01"),
            media(2, "Two", popularity=10, rating=9, votes=200, release_date="2024-01-01"),
            media(3, "Three", popularity=1, rating=8, votes=100, release_date="2022-01-01"),
        ],
    )
    configuration = storage(tmp_path)

    for sort_by, expected in (
        ("popularity", ["Two", "One", "Three"]),
        ("rating", ["Two", "Three", "One"]),
        ("recent", ["Two", "One", "Three"]),
    ):
        results = search({"sort_by": sort_by}, storage=configuration)
        assert [result["title"] for result in results] == expected

    filtered = search({"min_rating": 8, "min_votes": 100, "limit": 1}, storage=configuration)
    assert [result["title"] for result in filtered] == ["Two"]
    by_imdb = search({"imdb_id": "tt0000001"}, storage=configuration)
    assert [result["title"] for result in by_imdb] == ["One"]


def test_bedrock_titan_v2_request_and_normalization() -> None:
    class Client:
        def __init__(self) -> None:
            self.request: dict[str, Any] = {}

        def invoke_model(self, **kwargs: Any) -> dict[str, Any]:
            self.request = kwargs
            embedding = [2.0] + [0.0] * (EMBEDDING_DIMENSIONS - 1)
            return {"body": io.BytesIO(json.dumps({"embedding": embedding}).encode())}

    client = Client()
    vector = BedrockEmbedder("us-east-1", client=client).embed("hello")
    request = json.loads(client.request["body"])

    assert client.request["modelId"] == "amazon.titan-embed-text-v2:0"
    assert request == {"inputText": "hello", "dimensions": 256, "normalize": True}
    assert len(vector) == EMBEDDING_DIMENSIONS
    assert math.sqrt(sum(value * value for value in vector)) == pytest.approx(1.0)


def test_validation_and_function_url_handler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for params in ({"mode": "invalid"}, {"min_rating": "nan"}, {"limit": 101}, {"type": "book"}):
        with pytest.raises(ValueError):
            validate_params(params)
    with pytest.raises(ValueError):
        validate_params({"mode": "vector"})

    monkeypatch.setenv("QUERY_LOCAL_ROOT", str(tmp_path))
    auth_service = TokenService(master_api_key="query-test-master-key-with-32-bytes")
    master = auth_service.authenticate("query-test-master-key-with-32-bytes")
    credential, _ = auth_service.create_token(master, role="read")
    monkeypatch.setattr(handler_module, "get_auth_service", lambda: auth_service)
    headers = {"Authorization": f"Bearer {credential}"}

    unauthorized = handler({"requestContext": {"http": {"method": "GET"}}, "queryStringParameters": {}})
    assert unauthorized["statusCode"] == 401
    response = handler({
        "requestContext": {"http": {"method": "GET"}},
        "queryStringParameters": {},
        "headers": headers,
    })
    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == {"count": 0, "results": []}

    invalid = handler({
        "httpMethod": "GET",
        "queryStringParameters": {"mode": "invalid"},
        "headers": headers,
    })
    assert invalid["statusCode"] == 400
    assert handler({"httpMethod": "POST", "headers": headers})["statusCode"] == 405


def test_movie_and_tv_detail_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write(
        tmp_path / "media" / "catalog.parquet",
        [
            media(
                693134,
                "Dune",
                media_type="movie",
                titles={"en": "Dune", "fr": "Dune FR"},
                descriptions={"en": "Desert", "fr": "Désert"},
                torrents=[torrent(1, "Dune.2160p")],
            ),
            media(
                1396,
                "Breaking Bad",
                media_type="tv",
                titles={"en": "Breaking Bad", "fr": "Breaking Bad FR"},
                torrents=[torrent(2, "Breaking.Bad.S02E10", 2, 10)],
            ),
        ],
    )
    monkeypatch.setenv("QUERY_LOCAL_ROOT", str(tmp_path))
    master_key = "detail-test-master-key-with-32-bytes"
    auth_service = TokenService(master_api_key=master_key)
    master = auth_service.authenticate(master_key)
    credential, _ = auth_service.create_token(master, role="read")
    monkeypatch.setattr(handler_module, "get_auth_service", lambda: auth_service)

    def request(path: str, *, method: str = "GET", params=None, token: str = credential):
        return handler({
            "requestContext": {"http": {"method": method, "path": path}},
            "queryStringParameters": params or {},
            "headers": {"Authorization": f"Bearer {token}"},
        })

    movie_response = request("/movie/693134", params={"lang": "fr"})
    assert movie_response["statusCode"] == 200
    movie = json.loads(movie_response["body"])
    assert movie["media_key"] == "movie:693134"
    assert movie["media_type"] == "movie"
    assert movie["tmdb_id"] == 693134
    assert movie["title"] == "Dune FR"
    assert movie["description"] == "Désert"
    assert "torrents" not in movie
    assert "score" not in movie and "relevance" not in movie

    tv_response = request("/tv/1396")
    assert tv_response["statusCode"] == 200
    tv = json.loads(tv_response["body"])
    assert tv["media_key"] == "tv:1396"
    assert tv["title"] == "Breaking Bad"
    assert "torrents" not in tv

    search_response = request("/", params={"q": "Dune", "mode": "text"})
    assert search_response["statusCode"] == 200
    search_results = json.loads(search_response["body"])["results"]
    assert len(search_results) == 1
    assert "torrents" not in search_results[0]

    movie_torrents_response = request("/movie/693134/torrents")
    assert movie_torrents_response["statusCode"] == 200
    movie_torrents = json.loads(movie_torrents_response["body"])
    assert set(movie_torrents) == {"media_key", "media_type", "tmdb_id", "imdb_id", "count", "torrents"}
    assert movie_torrents["media_key"] == "movie:693134"
    assert movie_torrents["count"] == 1
    assert movie_torrents["torrents"][0]["name"] == "Dune.2160p"

    tv_torrents_response = request("/tv/1396/torrents")
    assert tv_torrents_response["statusCode"] == 200
    tv_torrents = json.loads(tv_torrents_response["body"])
    assert tv_torrents["media_key"] == "tv:1396"
    assert tv_torrents["count"] == 1
    assert tv_torrents["torrents"][0]["season"] == 2
    assert tv_torrents["torrents"][0]["episode"] == 10

    assert request("/movie/999/torrents")["statusCode"] == 404
    assert request("/movie/not-a-number/torrents")["statusCode"] == 400
    assert request("/movie/693134/torrents", params={"lang": "fr"})["statusCode"] == 400
    assert request("/movie/693134/torrents", method="POST")["statusCode"] == 405
    assert request("/movie/693134/torrents", token=master_key)["statusCode"] == 403
    assert request("/movie/999")["statusCode"] == 404
    assert request("/movie/not-a-number")["statusCode"] == 400
    assert request("/movie/693134", params={"season": "2"})["statusCode"] == 400
    assert request("/movie/693134", method="POST")["statusCode"] == 405
    assert request("/movie/693134", token=master_key)["statusCode"] == 403


def test_tv_season_episode_hierarchy_and_episode_torrent_pagination(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write(
        tmp_path / "media" / "catalog.parquet",
        [
            media(
                1396,
                "Breaking Bad",
                media_type="tv",
                torrents=[
                    torrent(1, "S01E01", 1, 1),
                    torrent(2, "S01E02", 1, 2),
                    torrent(3, "Season 1 pack", 1, None),
                    torrent(4, "S02E01", 2, 1),
                    torrent(5, "S02E10 A", 2, 10),
                    torrent(6, "S02E10 B", 2, 10),
                    torrent(7, "Season 2 pack", 2, None),
                    torrent(8, "Complete series", None, None),
                    torrent(9, "Season 3 pack", 3, None),
                ],
            ),
            media(999, "Empty Show", media_type="tv"),
        ],
    )
    monkeypatch.setenv("QUERY_LOCAL_ROOT", str(tmp_path))
    master_key = "hierarchy-test-master-key-with-32-bytes"
    auth_service = TokenService(master_api_key=master_key)
    master = auth_service.authenticate(master_key)
    credential, _ = auth_service.create_token(master, role="read")
    monkeypatch.setattr(handler_module, "get_auth_service", lambda: auth_service)

    def request(path: str, *, method: str = "GET", params=None, token: str = credential):
        return handler({
            "requestContext": {"http": {"method": method, "path": path}},
            "queryStringParameters": params or {},
            "headers": {"Authorization": f"Bearer {token}"},
        })

    seasons_response = request("/tv/1396/seasons")
    assert seasons_response["statusCode"] == 200
    seasons = json.loads(seasons_response["body"])
    assert seasons["count"] == 3
    assert seasons["seasons"] == [
        {"season": 1, "episode_count": 2, "torrent_count": 3},
        {"season": 2, "episode_count": 2, "torrent_count": 4},
        {"season": 3, "episode_count": 0, "torrent_count": 1},
    ]

    season_response = request("/tv/1396/seasons/2")
    assert season_response["statusCode"] == 200
    season = json.loads(season_response["body"])
    assert season["media_key"] == "tv:1396"
    assert season["season"] == 2
    assert season["episode_count"] == 2
    assert season["torrent_count"] == 4

    episodes_response = request("/tv/1396/seasons/2/episodes")
    assert episodes_response["statusCode"] == 200
    episodes = json.loads(episodes_response["body"])
    assert episodes["count"] == 2
    assert episodes["episodes"] == [
        {"episode": 1, "torrent_count": 1},
        {"episode": 10, "torrent_count": 2},
    ]

    empty_episodes = request("/tv/1396/seasons/3/episodes")
    assert empty_episodes["statusCode"] == 200
    assert json.loads(empty_episodes["body"])["episodes"] == []
    empty_show = request("/tv/999/seasons")
    assert empty_show["statusCode"] == 200
    assert json.loads(empty_show["body"])["seasons"] == []

    episode_response = request("/tv/1396/seasons/2/episodes/10")
    assert episode_response["statusCode"] == 200
    episode = json.loads(episode_response["body"])
    assert episode["season"] == 2
    assert episode["episode"] == 10
    assert episode["torrent_count"] == 2
    assert "torrents" not in episode

    torrents_response = request("/tv/1396/seasons/2/episodes/10/torrents")
    assert torrents_response["statusCode"] == 200
    torrents = json.loads(torrents_response["body"])
    assert torrents["total"] == 2
    assert torrents["count"] == 2
    assert torrents["offset"] == 0
    assert {item["name"] for item in torrents["torrents"]} == {"S02E10 A", "S02E10 B"}
    assert all(item["season"] == 2 and item["episode"] == 10 for item in torrents["torrents"])

    second_page = request(
        "/tv/1396/seasons/2/episodes/10/torrents",
        params={"limit": "1", "offset": "1"},
    )
    page = json.loads(second_page["body"])
    assert page["total"] == 2
    assert page["count"] == 1
    assert page["offset"] == 1
    assert page["torrents"][0]["name"] == "S02E10 B"

    beyond_page = request(
        "/tv/1396/seasons/2/episodes/10/torrents",
        params={"limit": "1", "offset": "2"},
    )
    assert json.loads(beyond_page["body"]) == {
        "media_key": "tv:1396",
        "media_type": "tv",
        "tmdb_id": 1396,
        "season": 2,
        "episode": 10,
        "total": 2,
        "count": 0,
        "offset": 2,
        "torrents": [],
    }

    assert request("/tv/1000/seasons")["statusCode"] == 404
    assert request("/tv/1396/seasons/4")["statusCode"] == 404
    assert request("/tv/1396/seasons/2/episodes/3")["statusCode"] == 404
    assert request("/tv/1396/seasons/2/episodes/3/torrents")["statusCode"] == 404
    assert request("/tv/1396/seasons/1001")["statusCode"] == 400
    assert request("/tv/1396/seasons/2/episodes/10001")["statusCode"] == 400
    assert request("/tv/1396/seasons/2/episodes/10/torrents", params={"limit": "0"})["statusCode"] == 400
    assert request("/tv/1396/seasons/2/episodes/10/torrents", params={"offset": "-1"})["statusCode"] == 400
    assert request("/tv/1396/seasons/2/episodes/10/torrents", params={"offset": "2147483648"})["statusCode"] == 400
    with pytest.raises(ValueError, match="2147483647"):
        get_tv_episode_torrents(1396, 2, 10, offset=2_147_483_648, storage=storage(tmp_path))
    assert request("/tv/1396/seasons", params={"season": "2"})["statusCode"] == 400
    assert request("/tv/1396/seasons/2/episodes/10/torrents", method="POST")["statusCode"] == 405
    assert request("/tv/1396/seasons/2/episodes/10/torrents", token=master_key)["statusCode"] == 403
