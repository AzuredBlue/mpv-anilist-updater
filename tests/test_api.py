import http.client
import io
import json
import urllib.error
import urllib.request

import pytest
from fakes import media

from anilist_updater import api
from anilist_updater.errors import AniListError, SkipUpdate
from anilist_updater.models import Status


def post(monkeypatch, response):
    def urlopen(*_args, **_kwargs):
        if isinstance(response, Exception):
            raise response
        return io.BytesIO(response)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return api.AniListClient("token")._post("query", {})  # ruff: ignore[private-member-access]


def test_post_returns_the_data(monkeypatch):
    assert post(monkeypatch, b'{"data": {"a": 1}}') == {"a": 1}


def test_titles_score_and_its_format_come_in_one_request(monkeypatch):
    calls = []

    def fake_post(query, variables):
        calls.append((query, variables))
        return {
            "Viewer": {"mediaListOptions": {"scoreFormat": "POINT_100"}},
            "Media": {"mediaListEntry": {"score": 85}},
            "Page": {"media": []},
        }

    client = api.AniListClient("token")
    monkeypatch.setattr(client, "_post", fake_post)
    assert client.search_titles("show", 1) == ([], {"format": "POINT_100", "value": 85})
    assert client.search_titles(None, 1) == ([], {"format": "POINT_100", "value": 85})
    assert client.search_titles("show") == ([], {"format": "POINT_100", "value": 0})
    assert [variables for _, variables in calls] == [{"id": 1, "search": "show"}, {"id": 1}, {"search": "show"}]
    assert ["Page(" in query for query, _ in calls] == [True, False, True]


def test_without_a_token_only_titles_are_asked_for(monkeypatch):
    calls = []
    client = api.AniListClient(None)
    monkeypatch.setattr(client, "_post", lambda *call: calls.append(call) or {"Page": {"media": []}})
    assert client.search_titles("show", 1) == ([], None)
    assert client.search_titles(None, 1) == ([], None)
    [(query, variables)] = calls
    assert "Viewer" not in query
    assert variables == {"search": "show"}


def test_prefetch_searches_in_one_request_and_search_answers_from_it(monkeypatch):
    calls = []

    def fake_post(_query, variables):
        calls.append(variables)
        return {f"{page}{i}": {"media": [media(i, 12)]} for i in range(3) for page in ("User", "Global")}

    client = api.AniListClient("token")
    monkeypatch.setattr(client, "_post", fake_post)
    client.prefetch([("Show Season 2", 2023), ("Show", 2023), ("Show Season 2", None), ("Show", 2023)], ["TV"])
    assert client.search("Show", 2023, ["TV"]) == ([media(1, 12)], [media(1, 12)])
    assert client.search("Show Season 2", None, ["TV"]) == ([media(2, 12)], [media(2, 12)])
    assert len(calls) == 1
    assert calls[0] == {
        "formats": ["TV"],
        "s0": "Show Season 2",
        "s1": "Show",
        "s2": "Show Season 2",
        "y0": 20230000,
        "y1": 20230000,
        "y2": 1,
    }


def test_without_a_token_the_search_skips_the_user_list_pages(monkeypatch):
    queries = []

    def fake_post(query, _variables):
        queries.append(query)
        return {"Global0": {"media": [media(1, 12)]}}

    client = api.AniListClient(None)
    monkeypatch.setattr(client, "_post", fake_post)
    assert client.search("Show", None, ["TV"]) == ([], [media(1, 12)])
    assert "Global0" in queries[0]
    assert "User" not in queries[0]


def test_search_makes_a_request_only_for_a_search_not_made_yet(monkeypatch):
    calls = []

    def fake_post(_query, variables):
        calls.append(variables)
        return {"User0": {"media": []}, "Global0": {"media": []}}

    client = api.AniListClient("token")
    monkeypatch.setattr(client, "_post", fake_post)
    client.search("Show", None, ["TV"])
    client.search("Show", None, ["TV"])
    client.search("Show", None, ["MOVIE"])
    assert len(calls) == 2


def test_media_by_id_asks_for_the_mal_id(monkeypatch):
    queries = []
    monkeypatch.setattr(
        api.AniListClient,
        "_post",
        lambda _self, query, _variables: queries.append(query) or {"Media": media(1, 12)},
    )

    api.AniListClient("token").media_by_id(1)

    assert "idMal" in queries[0]


@pytest.mark.parametrize(
    ("code", "retryable"),
    [(403, True), (429, True), (500, True), (503, True), (400, False), (401, False), (404, False)],
)
def test_http_errors_are_retryable_when_waiting_may_fix_them(monkeypatch, code, retryable):
    error = urllib.error.HTTPError("url", code, "reason", {}, io.BytesIO(b"{}"))
    with pytest.raises(AniListError) as caught:
        post(monkeypatch, error)
    assert (caught.value.status, caught.value.retryable) == (code, retryable)


class CutOff(io.BytesIO):
    def read(self, *_):
        raise http.client.IncompleteRead(b"")


@pytest.mark.parametrize("body", [CutOff(), io.BytesIO(b'{"errors": [{"message": null}]}'), io.BytesIO(b"[]")])
@pytest.mark.parametrize("code", [429, 502])
def test_an_unreadable_error_page_is_still_retryable(monkeypatch, code, body):
    with pytest.raises(AniListError, match="reason") as caught:
        post(monkeypatch, urllib.error.HTTPError("url", code, "reason", {}, body))
    assert (caught.value.status, caught.value.retryable) == (code, True)


@pytest.mark.parametrize("body", [b"null", b"[]", b'"x"', b"{}", b'{"data": null}', b'{"data": {"Media": null}}'])
def test_a_response_without_the_data_asked_for_is_retryable(monkeypatch, body):
    with pytest.raises(AniListError, match="unreadable") as caught:
        post(monkeypatch, body)
    assert caught.value.retryable


def test_a_server_error_inside_a_200_is_retryable(monkeypatch):
    with pytest.raises(AniListError, match="Internal Server Error") as caught:
        post(monkeypatch, b'{"errors": [{"message": "Internal Server Error", "status": 500}], "data": null}')
    assert (caught.value.status, caught.value.retryable) == (500, True)


@pytest.mark.parametrize("error", [OSError("no route"), http.client.IncompleteRead(b"")])
def test_connection_failures_are_retryable(monkeypatch, error):
    with pytest.raises(AniListError, match="Couldn't reach AniList") as caught:
        post(monkeypatch, error)
    assert caught.value.retryable


def test_maintenance_page_is_retryable_but_a_graphql_error_is_not(monkeypatch):
    with pytest.raises(AniListError, match="unreadable") as page:
        post(monkeypatch, b"<html>Down for maintenance</html>")
    assert page.value.retryable
    with pytest.raises(AniListError) as graphql:
        post(monkeypatch, b'{"errors": [{"message": "Invalid"}]}')
    assert not graphql.value.retryable


def test_the_outage_403_keeps_anilists_message(monkeypatch):
    body = b'{"errors": [{"message": "The AniList API has been temporarily disabled.", "status": 403}]}'
    error = urllib.error.HTTPError("url", 403, "Forbidden", {}, io.BytesIO(body))
    with pytest.raises(AniListError, match="temporarily disabled") as caught:
        post(monkeypatch, error)
    assert caught.value.retryable


@pytest.mark.parametrize(
    "raw",
    [b"token\n", b"\xef\xbb\xbftoken\r\n", "token\r\n".encode("utf-16"), b"\n token \n"],
    ids=["plain", "utf-8 with a byte order mark", "utf-16", "blank first line"],
)
def test_the_token_is_read_however_the_editor_saved_it(tmp_path, raw):
    path = tmp_path / "token.txt"
    path.write_bytes(raw)
    client = api.AniListClient.from_token_file(path)
    assert client._token == "token"  # ruff: ignore[private-member-access, hardcoded-password-string]


def test_saving_sends_only_what_is_given(monkeypatch):
    requests = []

    def urlopen(request, **_kwargs):
        requests.append(request)
        return io.BytesIO(b'{"data": {"SaveMediaListEntry": {"status": "CURRENT", "progress": 5}}}')

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    client = api.AniListClient("token")
    assert client.save_entry(1, Status.CURRENT, 5) == {"status": "CURRENT", "progress": 5}
    client.save_entry(1, score=0)

    sent = [json.loads(request.data)["variables"] for request in requests]
    assert sent == [{"mediaId": 1, "status": "CURRENT", "progress": 5}, {"mediaId": 1, "score": 0}]
    assert requests[0].get_header("Authorization") == "Bearer token"
    assert requests[0].get_header("User-agent") == "mpv-anilist-updater"  # urllib's own gets a 403


def test_an_invalid_token_is_an_authorisation_error(monkeypatch):
    body = io.BytesIO(b'{"errors": [{"message": "Invalid token", "status": 400}]}')
    with pytest.raises(AniListError, match="Invalid token") as caught:
        post(monkeypatch, urllib.error.HTTPError("url", 400, "Bad Request", {}, body))
    assert caught.value.status == 401


def test_an_unknown_id_is_a_skip(monkeypatch):
    error = urllib.error.HTTPError("url", 404, "Not Found", {}, io.BytesIO(b"{}"))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_k: (_ for _ in ()).throw(error))
    with pytest.raises(SkipUpdate, match="ID 5"):
        api.AniListClient(None).media_by_id(5)


def test_related_asks_once_and_only_for_entries_not_seen(monkeypatch):
    calls = []

    def fake_post(_query, variables):
        calls.append(variables)
        if "ids" in variables:
            return {"Page": {"media": [media(i, 12) for i in variables["ids"]]}}
        return {"User0": {"media": []}, "Global0": {"media": [media(1, 12)]}}

    client = api.AniListClient("token")
    monkeypatch.setattr(client, "_post", fake_post)
    client.search("Show", None, ["TV"])
    for _ in range(2):
        assert client.related([1, 2, 2]) == {1: media(1, 12), 2: media(2, 12)}
    assert calls[1:] == [{"ids": [2]}]


@pytest.mark.parametrize("page", [None, {}, {"media": None}, {"media": [{"id": 1}]}])
def test_incomplete_search_is_retryable(monkeypatch, page):
    client = api.AniListClient("token")
    monkeypatch.setattr(client, "_post", lambda *_: {"Global0": page, "User0": {"media": []}})
    with pytest.raises(AniListError) as caught:
        client.search("Show", None, ["TV"])
    assert caught.value.retryable


def test_wrong_media_id_is_retryable(monkeypatch):
    client = api.AniListClient("token")
    monkeypatch.setattr(client, "_post", lambda *_: {"Media": media(2, 12)})
    with pytest.raises(AniListError) as caught:
        client.media_by_id(1)
    assert caught.value.retryable
