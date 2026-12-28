import io
import json
import os
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
from pathlib import Path

import pytest

from anilist_updater import cli
from anilist_updater.api import AniListClient


def page(*media):
    return {"Page": {"media": list(media)}}


def media(anime_id, romaji, english=None, entry=None):
    return {
        "id": anime_id,
        "title": {"romaji": romaji, "english": english},
        "format": "TV",
        "seasonYear": 2022,
        "episodes": 24,
        "coverImage": {"large": f"{anime_id}.jpg"},
        "mediaListEntry": entry,
    }


def test_search_titles_flattens_matches(monkeypatch):
    client = AniListClient(None)
    data = page(media(1, "Aoashi", entry={"status": "CURRENT", "score": 8.5}), media(2, None, "Blue Giant"))
    monkeypatch.setattr(client, "_post", lambda _query, _variables: data)

    first, second = client.search_titles("aoashi")
    assert first == {
        "id": 1,
        "title": "Aoashi",
        "format": "TV",
        "year": 2022,
        "episodes": 24,
        "cover": "1.jpg",
        "status": "CURRENT",
        "score": 8.5,
    }
    assert (second["title"], second["status"], second["score"]) == ("Blue Giant", None, 0)


def test_score_action_returns_the_format_and_value(monkeypatch):
    monkeypatch.setattr(AniListClient, "from_token_file", lambda: AniListClient("token"))
    monkeypatch.setattr(AniListClient, "score", lambda _self, _anime_id: ("POINT_10_DECIMAL", 8.5))
    monkeypatch.setattr(cli, "Cache", lambda *_: pytest.fail("score must not load the cache"))

    response = cli.handle({"action": "score", "anime_id": 1})
    assert response["score"] == {"format": "POINT_10_DECIMAL", "value": 8.5}


def test_score_without_a_token_is_a_skip(monkeypatch):
    monkeypatch.setattr(AniListClient, "from_token_file", lambda: AniListClient(None))

    response = cli.handle({"action": "score", "anime_id": 1})
    assert (response["kind"], response["message"]) == ("skip", "Scoring needs an AniList token.")


def test_search_action_returns_results_without_touching_the_cache(monkeypatch):
    monkeypatch.setattr(AniListClient, "from_token_file", lambda: AniListClient(None))
    monkeypatch.setattr(AniListClient, "search_titles", lambda _self, query: [{"id": 1, "title": query}])
    monkeypatch.setattr(cli, "Cache", lambda *_: pytest.fail("search must not load the cache"))

    response = cli.handle({"action": "search", "query": "aoashi"})
    assert response["ok"]
    assert response["results"] == [{"id": 1, "title": "aoashi"}]


def test_invalid_request_is_an_error(monkeypatch):
    stdout = io.BytesIO()
    monkeypatch.setattr(cli.sys, "argv", ["anilistUpdater.py"])
    monkeypatch.setattr(cli.sys, "stdin", type("In", (), {"buffer": io.BytesIO(b"{nope")})())
    monkeypatch.setattr(cli.sys, "stdout", type("Out", (), {"buffer": stdout})())
    cli.main()
    assert json.loads(stdout.getvalue()) == {
        "ok": False,
        "kind": "error",
        "message": "Invalid request.",
        "info": None,
    }


def test_request_is_read_from_the_first_argument(monkeypatch):
    stdout = io.BytesIO()
    monkeypatch.setattr(cli.sys, "argv", ["anilistUpdater.py", '{"action": "bogus", "path": "x"}'])
    monkeypatch.setattr(cli.sys, "stdin", type("In", (), {"buffer": io.BytesIO(b"")})())
    monkeypatch.setattr(cli.sys, "stdout", type("Out", (), {"buffer": stdout})())
    monkeypatch.setattr(AniListClient, "from_token_file", lambda: AniListClient(None))
    cli.main()
    assert json.loads(stdout.getvalue())["message"] == "Unknown action: bogus"


def test_entry_point_runs_without_its_folder_on_the_path(tmp_path):
    # Embeddable Pythons (a ._pth file) and PYTHONSAFEPATH don't add the script's folder to sys.path
    entry_point = Path(__file__).parent.parent / "anilistUpdater.py"
    env = {**os.environ, "PYTHONSAFEPATH": "1"}
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true]
        [sys.executable, str(entry_point), "{nope"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
        check=False,
    )
    assert json.loads(result.stdout)["message"] == "Invalid request."
