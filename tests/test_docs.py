from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "endpoint",
    [
        "GET /",
        "GET /movie/{tmdb_id}",
        "GET /tv/{tmdb_id}",
        "GET /movie/{tmdb_id}/torrents",
        "GET /tv/{tmdb_id}/torrents",
        "GET /tv/{tmdb_id}/seasons",
        "GET /tv/{tmdb_id}/seasons/{season}",
        "GET /tv/{tmdb_id}/seasons/{season}/episodes",
        "GET /tv/{tmdb_id}/seasons/{season}/episodes/{episode}",
        "GET /tv/{tmdb_id}/seasons/{season}/episodes/{episode}/torrents",
        "POST /admin/tokens",
        "POST /auth/renew",
        "OPTIONS",
    ],
)
def test_readme_documents_every_http_endpoint(endpoint):
    assert endpoint in README


@pytest.mark.parametrize("action", ["admin", "info", "search", "renew"])
def test_readme_documents_every_authorization_action(action):
    assert f"`{action}`" in README


@pytest.mark.parametrize("status", ["400", "401", "403", "404", "405", "500", "502", "503"])
def test_readme_documents_api_errors(status):
    assert f"`{status}`" in README


def test_readme_documents_canonical_tmdb_storage_and_versioned_raw_cache():
    assert "movie:{tmdb_id}" in README
    assert "tv:{tmdb_id}" in README
    assert "cache/tmdb/v2/{append_sha256}/{media_type}_{tmdb_id}.json" in README
    assert "numeric `tmdb_id`" in README
    assert "binary image assets are not downloaded" in README


def test_readme_separates_torrent_subresources_from_search_and_detail():
    assert "Torrent objects are not included" in README
    assert "omit `base_score`, `score`, `relevance`, and `torrents`" in README
    assert "Exact-episode torrents use" in README
    assert "Season and series packs are excluded" in README
    assert "only from discovered torrents" in README
    assert "Season packs with a null episode contribute only to season-level" in README
    assert "0–2,147,483,647" in README


def test_aws_deployment_guide_is_linked_and_covers_environment_only_master_key():
    guide = ROOT / "docs" / "DEPLOYMENT.md"
    assert "docs/DEPLOYMENT.md" in README
    contents = guide.read_text(encoding="utf-8")
    assert "MASTER_API_KEY" in contents
    assert "sam build --use-container" in contents
    assert "sam deploy --guided" in contents
    assert "MasterApiKey` |" not in contents
