"""Minimal AniList GraphQL client on the standard library."""

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self

from .errors import AniListError, SkipUpdate
from .models import Status

if TYPE_CHECKING:
    import urllib.error

log = logging.getLogger(__name__)

API_URL = "https://graphql.anilist.co"
TOKEN_PATH = Path(__file__).resolve().parent.parent / "anilistToken.txt"
TIMEOUT = 10

_MEDIA_FIELDS = """
    fragment MediaFields on Media {
        id
        idMal
        title { romaji english }
        synonyms
        episodes
        duration
        format
        status
        coverImage { large }
        startDate { year }
        mediaListEntry { status progress }
        relations { edges { relationType node { id format } } }
    }
"""

_BY_IDS = (
    _MEDIA_FIELDS
    + """
    query($ids: [Int]) {
        Page(page: 1, perPage: 50) { media(id_in: $ids, type: ANIME) { ...MediaFields } }
    }
"""
)


def _search_query(count: int, *, user_lists: bool = True) -> str:
    """A query for `count` searches: a global page `Global{i}` each, and with `user_lists` a user list page."""
    variables = ", ".join(f"$s{i}: String, $y{i}: FuzzyDateInt" for i in range(count))
    pages = "\n".join(
        f"""{name}{i}: Page(page: 1, perPage: 20) {{
            media(search: $s{i}, type: ANIME, startDate_greater: $y{i}, format_in: $formats,
                  status_not: NOT_YET_RELEASED{on_list}) {{ ...MediaFields }}
        }}"""
        for i in range(count)
        for name, on_list in (("Global", ""), ("User", ", onList: true"))[: 2 if user_lists else 1]
    )
    return f"{_MEDIA_FIELDS} query($formats: [MediaFormat], {variables}) {{ {pages} }}"


_SEARCH_TITLES = """
        Page(page: 1, perPage: 8) {
            media(search: $search, type: ANIME, sort: SEARCH_MATCH) {
                id
                title { romaji english }
                format
                seasonYear
                episodes
                coverImage { large }
                mediaListEntry { status score }
            }
        }
"""

_SAVE_ENTRY = """
    mutation($mediaId: Int, $progress: Int, $status: MediaListStatus, $score: Float) {
        SaveMediaListEntry(mediaId: $mediaId, progress: $progress, status: $status, score: $score) {
            status
            progress
        }
    }
"""

_SCORE_FORMAT = "Viewer { mediaListOptions { scoreFormat } }"
_SCORE = "Media(id: $id, type: ANIME) { mediaListEntry { score } }"

_MEDIA_BY_ID = """
    query($id: Int) {
        Media(id: $id, type: ANIME) {
            id
            idMal
            title { romaji english }
            episodes
            coverImage { large }
            mediaListEntry { status progress }
        }
    }
"""


def _valid_entry(entry: object) -> bool:
    return (
        isinstance(entry, dict)
        and entry.get("status") in tuple(Status)
        and type(entry.get("progress")) is int
        and entry["progress"] >= 0
    )


def _checked_media(media: object) -> dict[str, Any]:
    if (
        not isinstance(media, dict)
        or type(media.get("id")) is not int
        or not isinstance(media.get("title"), dict)
        or "episodes" not in media
    ):
        raise AniListError("AniList sent incomplete media data.", retryable=True)
    return media


def media_entry(media: dict[str, Any]) -> dict[str, Any] | None:
    """Read the selected anime's list state. Only an explicit null means it is missing from the list.

    Raises:
        AniListError: If the list state is incomplete.
    """
    if "mediaListEntry" not in media or (
        media["mediaListEntry"] is not None and not _valid_entry(media["mediaListEntry"])
    ):
        raise AniListError("AniList sent incomplete list data.", retryable=True)
    return media["mediaListEntry"]


def _media_page(page: object) -> list[dict[str, Any]]:
    if not isinstance(page, dict) or not isinstance(page.get("media"), list):
        raise AniListError("AniList sent an incomplete page.", retryable=True)
    return [_checked_media(media) for media in page["media"]]


def media_title(media: dict[str, Any]) -> str | None:
    """The romaji title, or the English one when there is none."""
    return media["title"].get("romaji") or media["title"].get("english")


def media_cover(media: dict[str, Any]) -> str | None:
    """The address of the cover."""
    return (media.get("coverImage") or {}).get("large")


def _error_message(error: "urllib.error.HTTPError") -> str:
    import http.client  # ruff: ignore[import-outside-top-level]

    try:
        message = json.load(error)["errors"][0]["message"]
    except (OSError, http.client.HTTPException, ValueError, KeyError, IndexError, TypeError):
        message = None
    message = message or str(error.reason)
    if error.code == 429:
        message += f" (retry in {error.headers.get('Retry-After', '?')}s)"
    return message


def _refusal(message: str, status: int | None) -> AniListError:
    if message == "Invalid token":
        return AniListError(message, 401)
    return AniListError(message, status, retryable=status in {403, 429} or (status or 0) >= 500)


class AniListClient:
    """The AniList operations the updater needs."""

    def __init__(self, token: str | None) -> None:
        """Create a client; without a token only public data is readable."""
        self._token = token
        self._searches: dict[
            tuple[str, int | None, tuple[str, ...]], tuple[list[dict[str, Any]], list[dict[str, Any]]]
        ] = {}
        self._entries: dict[int, dict[str, Any]] = {}

    @classmethod
    def from_token_file(cls, path: Path = TOKEN_PATH) -> Self:
        """Read the token from `path`, also when Notepad or PowerShell saved it with a byte order mark or as UTF-16."""
        try:
            raw = path.read_bytes()
        except OSError:
            return cls(None)
        words = raw.decode("utf-16" if raw[:2] in {b"\xff\xfe", b"\xfe\xff"} else "ascii", "ignore").split()
        return cls(words[0] if words else None)

    def _post(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        # Imported here: a cache hit never gets this far, and they are a quarter of the start-up time.
        import http.client  # ruff: ignore[import-outside-top-level]
        import urllib.error  # ruff: ignore[import-outside-top-level]
        import urllib.request  # ruff: ignore[import-outside-top-level]

        # AniList rejects the default Python-urllib agent with a 403.
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "mpv-anilist-updater",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        body = json.dumps({"query": query, "variables": variables}).encode()
        request = urllib.request.Request(API_URL, body, headers)

        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:  # ruff: ignore[suspicious-url-open-usage]
                payload = json.load(response)
        except urllib.error.HTTPError as e:
            raise _refusal(_error_message(e), e.code) from e
        except (OSError, http.client.HTTPException) as e:
            raise AniListError(f"Couldn't reach AniList: {e}", retryable=True) from e
        except ValueError as e:
            raise AniListError("AniList sent an unreadable response.", retryable=True) from e

        payload = payload if isinstance(payload, dict) else {}
        if errors := payload.get("errors"):
            raise _refusal(errors[0].get("message", "Unknown error"), errors[0].get("status"))
        data = payload.get("data")
        if not isinstance(data, dict) or not data or None in data.values():
            raise AniListError("AniList sent an unreadable response.", retryable=True)
        return data

    def require_token(self) -> None:
        """Raise an `AniListError` if there is no token, as the user's list can't be read or changed without one.

        Raises:
            AniListError: If there is no token.
        """
        if not self._token:
            raise AniListError("No AniList token found. Put it in anilistToken.txt.", 401)

    def prefetch(self, searches: list[tuple[str, int | None]], formats: list[str]) -> None:
        """Run the searches not made yet in one request, for `search` and `related` to answer from.

        Args:
            searches (list[tuple[str, int | None]]): Titles and years to search.
            formats (list[str]): The media formats for all of them.
        """
        wanted = [s for s in dict.fromkeys(searches) if (*s, tuple(formats)) not in self._searches]
        if not wanted:
            return
        variables: dict[str, Any] = {"formats": formats}
        for i, (title, year) in enumerate(wanted):
            variables |= {f"s{i}": title, f"y{i}": year * 10000 if year else 1}
        data = self._post(_search_query(len(wanted), user_lists=bool(self._token)), variables)
        for i, (title, year) in enumerate(wanted):
            user = _media_page(data.get(f"User{i}")) if self._token else []
            everything = _media_page(data.get(f"Global{i}"))
            self._searches[title, year, tuple(formats)] = (user, everything)
            for media in [*user, *everything]:
                self._entries.setdefault(media["id"], media)

    def search(
        self, title: str, year: int | None, formats: list[str]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Search the user's list and all of AniList, once per title, year and formats.

        Returns:
            tuple[list[dict[str, Any]], list[dict[str, Any]]]: User list results, then global results.
        """
        self.prefetch([(title, year)], formats)
        return self._searches[title, year, tuple(formats)]

    def related(self, ids: list[int]) -> dict[int, dict[str, Any]]:
        """Fetch entries by ID in one request, for the prequels and sequels a search didn't return.

        Returns:
            dict[int, dict[str, Any]]: The entries AniList knows, by ID.
        """
        wanted = [i for i in dict.fromkeys(ids) if i not in self._entries][:50]
        if wanted:
            for media in _media_page(self._post(_BY_IDS, {"ids": wanted}).get("Page")):
                self._entries[media["id"]] = media
        return {i: self._entries[i] for i in ids if i in self._entries}

    def search_titles(
        self, query: str | None, anime_id: int | None = None
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        """Look up anime by title and the user's score for one, for the correction overlay, in one light request.

        Args:
            query (str | None): The title, or None to only read the score.
            anime_id (int | None): The anime to read the score of.

        Returns:
            tuple[list[dict[str, Any]], dict[str, Any] | None]: The matches, best first, each with `id`,
                `title`, `format`, `year`, `episodes`, `cover`, and the user's list `status` (None if not on the
                list) and `score` (0 when unscored). Then the `ScoreFormat` the user chose on AniList as `format`,
                with the `value` for `anime_id`, or None if there is no token.
        """
        variables: dict[str, Any] = {}
        parameters, fields = [], []
        if self._token:
            fields.append(_SCORE_FORMAT)
            if anime_id:
                parameters.append("$id: Int")
                fields.append(_SCORE)
                variables["id"] = anime_id
        if query:
            parameters.append("$search: String")
            fields.append(_SEARCH_TITLES)
            variables["search"] = query
        if not variables:
            return [], None

        data = self._post(f"query({', '.join(parameters)}) {{ {' '.join(fields)} }}", variables)
        results = [
            {
                "id": m["id"],
                "title": media_title(m),
                "format": m["format"],
                "year": m["seasonYear"],
                "episodes": m["episodes"],
                "cover": media_cover(m),
                "status": (m["mediaListEntry"] or {}).get("status"),
                "score": (m["mediaListEntry"] or {}).get("score") or 0,
            }
            for m in (data["Page"]["media"] if query else [])
        ]
        if not self._token:
            return results, None
        entry = data["Media"]["mediaListEntry"] if anime_id else None
        return results, {
            "format": data["Viewer"]["mediaListOptions"]["scoreFormat"],
            "value": (entry or {}).get("score") or 0,
        }

    def media_by_id(self, anime_id: int) -> dict[str, Any]:
        """Fetch one entry by AniList ID.

        Raises:
            SkipUpdate: If no such anime exists.
            AniListError: If the request fails.
        """
        try:
            media = _checked_media(self._post(_MEDIA_BY_ID, {"id": anime_id}).get("Media"))
        except AniListError as e:
            if e.status == 404:
                raise SkipUpdate(f"Could not find anime with AniList ID {anime_id}.") from e
            raise
        if media["id"] != anime_id:
            raise AniListError("AniList returned a different anime.", retryable=True)
        return media

    def save_entry(
        self,
        anime_id: int,
        status: Status | None = None,
        progress: int | None = None,
        score: float | None = None,
    ) -> dict[str, Any]:
        """Create or update a list entry, sending only what is given.

        Args:
            anime_id (int): The AniList ID.
            status (Status | None): The new status.
            progress (int | None): The new progress.
            score (float | None): The new score, in the user's score format.

        Returns:
            dict[str, Any]: The saved entry's `status` and `progress`.

        Raises:
            AniListError: If AniList fails to confirm the update.
        """
        self.require_token()
        variables = {"mediaId": anime_id, "status": status, "progress": progress, "score": score}
        variables = {k: v for k, v in variables.items() if v is not None}
        saved = self._post(_SAVE_ENTRY, variables).get("SaveMediaListEntry")
        if not _valid_entry(saved) or (progress is not None and saved["progress"] != progress):
            raise AniListError("AniList did not confirm the update.", retryable=True)
        return saved
