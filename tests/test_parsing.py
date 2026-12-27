import pytest

from shared.parsing import build_embedding_text, parse_torrent_name
from shared.schema import media_record


@pytest.mark.parametrize(
    ("name", "media_type", "season", "episode", "quality"),
    [
        ("Dune.Part.Two.2024.2160p.WEB-DL", "movie", None, None, "2160p"),
        ("Breaking.Bad.S02E10.1080p.WEB-DL", "tv", 2, 10, "1080p"),
        ("Some.Show.2x03.720p.HDTV", "tv", 2, 3, "720p"),
        ("Some.Show.S05.1080p.WEB-DL", "tv", 5, None, "1080p"),
    ],
)
def test_parse_torrent_name(name, media_type, season, episode, quality):
    parsed = parse_torrent_name(name)
    assert parsed["media_type"] == media_type
    assert parsed["season"] == season
    assert parsed["episode"] == episode
    assert parsed["quality"] == quality
    assert parsed["title"]


def test_ptn_instance_api_extracts_exact_movie_title_and_year():
    parsed = parse_torrent_name("Dune.Part.Two.2024.2160p.WEB-DL")
    assert parsed["title"] == "Dune Part Two"
    assert parsed["year"] == 2024
    assert parsed["quality"] == "2160p"


def test_parser_fallback_handles_ptn_failures(monkeypatch):
    def fail(*args):
        raise ValueError("invalid name")

    monkeypatch.setattr("shared.parsing.PTN.parse", fail)
    parsed = parse_torrent_name("Breaking.Bad.S02E10.1080p.WEB-DL")
    assert parsed["title"] == "Breaking Bad"
    assert parsed["season"] == 2
    assert parsed["episode"] == 10
    assert parsed["quality"] == "1080p"


def test_embedding_text_is_multilingual_and_bounded_to_top_five_actors():
    record = media_record(
        media_type="movie",
        tmdb_id=693134,
        titles={"en": "Dune: Part Two", "fr": "Dune : Deuxième Partie", "de": "Dune 2"},
        descriptions={"en": "Desert planets", "fr": "Planètes désertiques"},
        actors=["Actor 1", "Actor 2", "Actor 3", "Actor 4", "Actor 5", "Actor 6"],
        director="Denis Villeneuve",
        genres=["Science Fiction", "Adventure"],
        franchise="Dune Collection",
    )
    text = build_embedding_text(record)
    assert "Title (en): Dune: Part Two" in text
    assert "Title (fr): Dune : Deuxième Partie" in text
    assert "Title (de)" not in text
    assert "Actor 5" in text
    assert "Actor 6" not in text
    assert "Franchise: Dune Collection" in text
    assert "Description (fr): Planètes désertiques" in text


def test_empty_torrent_name_is_rejected():
    with pytest.raises(ValueError, match="must not be empty"):
        parse_torrent_name("  ")
