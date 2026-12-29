"""Find the AniList entry for a parsed file, including absolute episode numbers across seasons."""

import logging
import re
import unicodedata
from collections import UserDict
from collections.abc import Callable, Iterator
from dataclasses import replace
from difflib import SequenceMatcher
from itertools import islice, takewhile
from operator import itemgetter
from typing import Any

from .api import AniListClient, media_cover, media_entry, media_title
from .errors import SkipUpdate
from .models import AnimeInfo, FileInfo, Status
from .release import ROMAN, TITLE_MARKS, fold_title

log = logging.getLogger(__name__)

Media = dict[str, Any]

TIMES_SIGN = chr(0xD7)  # AniList writes "Durarara!!" sequels with it, which a search for "X2" doesn't find
_TIMES = re.compile(r"\bx(?=\d\b)", re.IGNORECASE)
_ACT = re.compile(r"\s+Acte?\s+(?P<n>\d|I{1,3}|IV|V)$", re.IGNORECASE)
_HONORIFIC = re.compile(r"\b(\w{3,}?)(san|kun|chan|sama)\b", re.IGNORECASE)
_MOVIE_NUMBER = re.compile(r"\bMovie\s+\d+\b", re.IGNORECASE)

DEFAULT_FORMATS = ["TV", "TV_SHORT", "MOVIE", "SPECIAL", "OVA", "ONA"]
MAIN_FORMATS = {"TV", "ONA"}
SINGLE_FORMATS = {"OVA", "SPECIAL", "MOVIE"}
EXTRA_FORMATS = ["OVA", "SPECIAL", "ONA"]
# Words that say what an entry is, which a release and AniList put in different places or leave out
_FORMAT_WORDS = re.compile(
    r"\b(?:(?:the\s+)?movie|gekijouban|ova|oad|oav|ona|specials?|tv)\b|\((?:19|20)\d\d\)", re.IGNORECASE
)
SIMILAR = 0.85  # two titles spelled at least this alike are the same one
SIMILAR_SEASON = 0.8  # and so are two a little less alike, when the entry also names the file's season
SAME_WORD = 0.65  # a title of one word less alike than this is another word ("Eruyase", "Yaseruyagi")
MIN_PREFIX = 8  # a title this long may be only the start of AniList's
TV_FORMATS = {"TV", "TV_SHORT"}
EXACT = 3  # the score of an entry titled exactly like the search
# A search shortened to find an entry keeps at least this many letters, and drops at most this many words.
MIN_LETTERS = 6
MAX_DROPPED_WORDS = 3
MIN_WORDS_IN_OTHER_NAME = 3  # an other name found by its words alone needs this many, to be no coincidence
MIN_TAIL_LETTERS = 10  # a title without its first words is searched only when it keeps this many letters
ARTICLES = {"the", "a", "an"}
# Words of a title that tell a show's shorts from the show
_SHORTS_WORDS = re.compile(r"\b(?:omake|shorts|mini anime)\b", re.IGNORECASE)
MIN_SUBTITLE_WORDS = 3  # a title without its first word is searched only when it keeps this many
SEASON_FORMATS = MAIN_FORMATS | {"TV_SHORT"}
# Shorter than this is a short, not a main season.
MIN_DURATION = 21
DEFAULT_SEASON_LENGTH = 12
ONE_COUR = 13
MAX_SPECIALS = 4
# TV listings split an entry longer than this into seasons, of more than about this many episodes each
LONG_RUNNING = 100
LISTED_SEASON = 25


def _is_series_start(media: Media) -> bool:
    duration = media.get("duration")
    # A film can be listed as an ONA of one episode
    return (
        media.get("format") in MAIN_FORMATS
        and (media["format"] == "TV" or media.get("episodes") != 1)
        and (duration > MIN_DURATION if duration is not None else media.get("status") == "RELEASING")
    )


def _season_formats(media: Media) -> set[str]:
    """The formats that count as seasons next to this one: shorts only in a series made of shorts."""
    return MAIN_FORMATS if _is_series_start(media) else SEASON_FORMATS


def _all_names(media: Media) -> list[str]:
    return [name for name in [*media["title"].values(), *media.get("synonyms", [])] if name]


def _titles(media: Media) -> list[str]:
    return [fold_title(name) for name in _all_names(media)]


def _names(media: Media, title: str | None) -> bool:
    folded = fold_title(title or "")
    return any(folded in name for name in _titles(media))


def _score(media: Media, title: str) -> int:
    """3 for an entry titled exactly that, 2 for one with that synonym, 1 for one naming it, 0 for neither."""
    folded = fold_title(title)
    titles = [fold_title(name) for name in media["title"].values() if name]
    if folded in titles:
        return 3
    synonyms = [fold_title(name) for name in media.get("synonyms", [])]
    return 2 if folded in synonyms else int(any(folded in name for name in [*titles, *synonyms]))


def _has_words(media: Media, text: str) -> bool:
    """Whether one title of the entry has every word of a longer text, in any order ("Legend of Raoh: Chapter of Death")."""
    words = set(re.findall(r"\w+", text.lower()))
    return len(words) >= MIN_WORDS_IN_OTHER_NAME and any(
        words <= set(re.findall(r"\w+", name.lower())) for name in _all_names(media)
    )


def _has_marks(media: Media, marks: str) -> bool:
    return any((m := TITLE_MARKS.search(name)) and m[1] == marks for name in media["title"].values() if name)


def _has_phrase(media: Media, text: str) -> bool:
    """Whether the text is a run of whole words of one title of the entry ("of the Ring" is not in "of the Rings")."""
    words = re.findall(r"\w+", text.casefold())
    for name in _all_names(media):
        tokens = re.findall(r"\w+", name.casefold())
        if any(tokens[i : i + len(words)] == words for i in range(len(tokens) - len(words) + 1)):
            return True
    return False


def _only_shorts(pool: list[Media], title: str) -> list[Media]:
    """The entries that also carry the title's "Omake Shorts", so that a show's shorts never count as the show."""
    words = _SHORTS_WORDS.findall(title)
    return [m for m in pool if all(_has_phrase(m, word) for word in words)]


def _to_front(pool: list[Media], first: Media | None) -> list[Media]:
    return [first, *(m for m in pool if m is not first)] if first else pool


def _headed(media: Media, title: str) -> bool:
    """Whether one title of the entry is that title and a subtitle ("Demon Slayer: Kimetsu no Yaiba")."""
    return any(fold_title(name.split(":")[0]) == fold_title(title) for name in media["title"].values() if name)


def _choose(
    user_list: list[Media],
    everything: list[Media],
    title: str,
    *,
    series: bool = False,
    marks: str = "",
) -> list[Media]:
    """The results to read: the user's list, unless AniList's own results name the title better.

    The list is searched with the same fuzzy match, so a title it doesn't hold can still return another show
    ("K ON" -> "NHK ni Youkoso!"). The entry named best goes first (an exact title, then an exact synonym such as
    "Dr.STONE Season 3" for "Dr. STONE: NEW WORLD"), and among equals the one ending in the file's "!!" ("K-ON!!"
    is not "K-ON!"). For a file that names no format, a TV series naming it goes before a one-off
    ("Natsume's Book of Friends" is also a crossover ONA's synonym).
    """
    pool = user_list or everything
    if (
        user_list
        and everything
        and max(_score(m, title) for m in everything) > max(_score(m, title) for m in user_list)
    ):
        pool = everything
    pool = _to_front(pool, max(pool, key=lambda m: _score(m, title), default=None))
    same = (m for m in pool if _score(m, title) == _score(pool[0], title) and _has_marks(m, marks))
    pool = _to_front(pool, next(same, None))
    if series and pool and _score(pool[0], title) < EXACT:
        pool = _to_front(pool, next((m for m in pool if m["format"] in TV_FORMATS and _score(m, title)), None))
        # "Demon Slayer" is another name of a short, "Onigiri", and the start of the title of the series
        if _score(pool[0], title) and not _is_series_start(pool[0]):
            pool = _to_front(pool, next((m for m in pool if _is_series_start(m) and _headed(m, title)), None))
    return pool


class _Graph(UserDict[int, Media]):
    """Entries by ID: the search results, and what `fetch` adds for the relations they lack."""

    def __init__(self, media: list[Media], fetch: Callable[[list[int]], dict[int, Media]] | None = None) -> None:
        super().__init__((m["id"], m) for m in media)
        self.fetch = fetch

    def load(self, ids: list[int]) -> None:
        if self.fetch and (missing := [i for i in ids if i not in self]):
            # An announced sequel has no episodes yet, and the searches leave it out too
            found = self.fetch(missing)
            self.update({i: m for i, m in found.items() if m.get("status") != "NOT_YET_RELEASED"})


def _related(media: Media, relation: str, by_id: _Graph, formats: set[str] | None = None) -> list[Media]:
    nodes = [e["node"] for e in media.get("relations", {}).get("edges", []) if e["relationType"] == relation]
    ids = [node["id"] for node in nodes if not formats or node.get("format") in formats]
    by_id.load(ids)
    return [by_id[i] for i in ids if i in by_id]


def _sole_prequels(media: Media, graph: _Graph) -> Iterator[Media]:
    # The prequels back from an entry, one at a time; the walk ends where an entry has none or several.
    cursor, seen = media, {media["id"]}
    while len(earlier := [p for p in _related(cursor, "PREQUEL", graph) if p["id"] not in seen]) == 1:
        cursor = earlier[0]
        seen.add(cursor["id"])
        yield cursor


def _loses_marks(media: Media, by_id: _Graph, marks: str) -> bool:
    """Whether going back from this season would leave the title's "!!" behind ("K-ON!!" before "K-ON!")."""
    prequels = _related(media, "PREQUEL", by_id)
    return bool(prequels) and _has_marks(media, marks) and not any(_has_marks(p, marks) for p in prequels)


def _watching(media: Media) -> bool:
    entry = media.get("mediaListEntry")
    status = entry.get("status") if isinstance(entry, dict) else None
    return isinstance(status, str) and status in {Status.CURRENT, Status.REPEATING}


def _first_season(
    node: Media,
    by_id: _Graph,
    title: str,
    formats: set[str],
    stop: Callable[[Media], bool] | None = None,
) -> Media:
    """Walk back to the first season still named like the title; AniList may rank a later one first.

    A prequel with another name ("Bleach" before "Bleach: Sennen Kessen-hen") or several to choose from end the walk,
    and so does an entry that `stop` accepts. A movie or special in between is crossed.
    """
    season = cursor = node
    visited = {node["id"]}
    while not (stop and stop(season)):
        prequels = [p for p in _related(cursor, "PREQUEL", by_id) if p["id"] not in visited]
        named = [p for p in prequels if p["format"] in formats and _names(p, title)]
        step = named or [p for p in prequels if p["format"] not in formats]
        if len(step) != 1:
            break
        cursor = step[0]
        visited.add(cursor["id"])
        if cursor["format"] in formats:
            season = cursor
    return season


def _next_sequel(sequels: list[Media], title: str | None, formats: set[str]) -> Media | None:
    """The sequel to follow: a real season over a movie or special that also continues the story.

    Several seasons are told apart by the title; if that doesn't, the chain ends rather than guess.
    """
    seasons = [s for s in sequels if s["format"] in formats]
    if not seasons:
        return sequels[0] if sequels else None
    if len(seasons) > 1 and title:
        seasons = [s for s in seasons if _names(s, title)] or seasons
    return seasons[0] if len(seasons) == 1 else None


def main_series(
    candidates: list[Media],
    title: str | None = None,
    fetch: Callable[[list[int]], dict[int, Media]] | None = None,
    start: Media | None = None,
) -> list[Media] | None:
    """Order the main seasons by following SEQUEL relations from the first main TV/ONA.

    Args:
        candidates (list[Media]): Search results; a sequel missing from them is fetched, or ends the chain.
        title (str | None): The searched title; the chain starts at the first season named like it, not at
            the best result.
        fetch (Callable[[list[int]], dict[int, Media]] | None): Loads entries by ID, for the relations that
            the results lack.
        start (Media | None): The entry to start from instead, when the file's season or part names it.

    Returns:
        list[Media] | None: The seasons in order, or None if there is no main series among them.
            Without a full-length one, a series of shorts (TV_SHORT, short ONA) makes the chain.
    """
    by_id = _Graph(candidates, fetch)
    node = (
        start
        or next((m for m in candidates if _is_series_start(m)), None)
        or next((m for m in candidates if m["format"] in SEASON_FORMATS), None)
    )
    if node is None:
        return None
    formats = _season_formats(node)
    if title and not start:
        node = _first_season(node, by_id, title, formats)

    series = [node]
    visited = {node["id"]}
    while (node := _next_sequel(_related(node, "SEQUEL", by_id), title, formats)) and node["id"] not in visited:
        visited.add(node["id"])
        if node["format"] in formats:
            series.append(node)
    return series


def locate_episode(series: list[Media] | None, absolute: int) -> tuple[Media, int] | None:
    """Find the season holding an absolute episode number.

    Returns:
        tuple[Media, int] | None: The season and the episode relative to it, or None if it is past the end.
    """
    passed = 0
    for i, season in enumerate(series or []):
        length = season.get("episodes") or DEFAULT_SEASON_LENGTH
        # A still-airing last season has no episode count; the episode must belong to it.
        open_ended = not season.get("episodes") and i == len(series) - 1
        if open_ended or passed + length >= absolute:
            return season, absolute - passed
        passed += length
    return None


def _to_info(media: Media, episode: int, file: FileInfo) -> AnimeInfo:
    entry = media_entry(media)
    return AnimeInfo(
        anime_id=media["id"],
        anime_name=media_title(media),
        episode=episode,
        current_progress=entry["progress"] if entry else None,
        total_episodes=media.get("episodes"),
        current_status=Status(entry["status"]) if entry else None,
        guessed_name=file.query,
        absolute_episode=file.episode,
        mal_id=media.get("idMal"),
        cover=media_cover(media),
    )


_SPELLED = ["first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth"]


def _season_bases(media: Media, number: int) -> list[str]:
    """The entry's names without that season ("Show" for "Show 2nd Season" or "Show II"), of those that name it."""
    ordinals = "|".join([rf"{number}(?:st|nd|rd|th)", *_SPELLED[number - 1 : number]])
    ends = "|".join([str(number), *list(ROMAN)[number - 1 : number]])
    season = re.compile(
        rf"\b(?:(?:{ordinals}) (?:Season|Stage)(?!\s*\d)|Season {number}|S{number})\b|\s(?:{ends})\s*$",
        re.IGNORECASE,
    )
    return [season.sub("", name) for name in _all_names(media) if season.search(name)]


def _names_season(media: Media, title: str, number: int) -> bool:
    """Whether the entry is named as that season of the title ("Show 2nd Season", "Show II"), not "Show Part 2"."""
    return any(fold_title(base) == fold_title(title) for base in _season_bases(media, number))


def _names_part(media: Media, title: str, number: int) -> bool:
    """Whether the entry is named as that part of the title ("JoJo's Bizarre Adventure Part 6"), a story arc."""
    part = re.compile(rf"\bPart {number}\b", re.IGNORECASE)
    return any(fold_title(name).startswith(fold_title(title)) and part.search(name) for name in _all_names(media))


_NUMBERED_OTHERWISE = re.compile(r"\b(?:Part|Pt|Cour|Act|Movie|Film|Stage|Vol|OVA)\b", re.IGNORECASE)
_ORDINALS = {*_SPELLED[1:], "2nd", "3rd", *(f"{n}th" for n in range(4, 11))}
_MARKER = re.compile(r"season|part|cour|stage|the|of|and|no|to|wa|ga|ni|\d+(?:st|nd|rd|th)?|[ivx]+")


def _common(names: list[list[str]]) -> int:
    """How many words the names start with in common."""
    return next(
        (i for i, words in enumerate(zip(*names, strict=False)) if len(set(words)) > 1),
        min(map(len, names), default=0),
    )


def _listed_seasons(series: list[Media]) -> list[list[Media]]:
    """The seasons as TV listings count them: an entry going on with the one before is the same season.

    "Stardust Crusaders - Egypt-hen", "Stone Ocean Part 2" and "Steel Ball Run - 2nd & 3rd STAGE" share more of
    their name with the entry before than the series does, or add a part ("2nd Season Part 2").
    """
    words = [re.findall(r"\w+", (media_title(m) or "").casefold()) for m in series]
    # The series' name, from the entries that start like the first one (a sequel named otherwise has none of it)
    shared = _common([w for w in words if w[:1] == words[0][:1]])
    seasons: list[list[Media]] = []
    for i, media in enumerate(series):
        common = _common(words[i - 1 : i + 1]) if i else 0
        rest = words[i][common:]
        # "act II: Second Season" is the season after "act II"
        named_on = any(not _MARKER.fullmatch(w) for w in words[i][shared:common])
        named_on = named_on and not (rest[1:2] == ["season"] and rest[0] in _ORDINALS)
        if i and rest and (named_on or rest[0] in {"part", "cour"}):
            seasons[-1].append(media)
        else:
            seasons.append([media])
    return seasons


def _related_to_title(results: list[Media], file: FileInfo) -> list[Media]:
    """The results, unless none has anything to do with the title ("Monogatari Series Season 2" -> "Saiunkoku ...")."""
    if (file.season or 0) > 1 and not (file.part or file.media_format):
        return results if any(_score(m, file.title) for m in results) else []
    if " " in file.title or not file.title.isascii() or any(_score(m, file.title) for m in results):
        return results
    alike = (_similarity(_key(file.title), name) for m in results for name in _all_names(m))
    return results if max(alike, default=1) >= SAME_WORD else []


def _numbered_season(media: Media, number: int) -> bool:
    ordinal = re.compile(rf"\b(?:{number}(?:st|nd|rd|th) Season|Season {number})\b", re.IGNORECASE)
    return any(ordinal.search(name) for name in _all_names(media))


def _of_a_later_title(media: Media, series: list[Media], number: int) -> bool:
    """Whether it numbers the seasons of a sequel ("Show: Reboot 2nd Season", after "Show: Reboot")."""
    bases = {fold_title(base) for base in _season_bases(media, number)}
    later = tuple(fold_title(name) for m in series[1:] for name in m["title"].values() if name)
    return any(base.startswith(later) for base in bases)


def _called_season(media: Media, number: int) -> bool:
    """Whether another name is a title and that number, no part or film ("KnY 3")."""
    return any(
        name.isascii() and re.fullmatch(rf"[^\W\d][^\d]*\s{number}", name) and not _NUMBERED_OTHERWISE.search(name)
        for name in media.get("synonyms", [])
    )


def _finales(season: Media, graph: _Graph) -> list[Media]:
    """The full-length specials a season ends with ("Attack on Titan" S04E29 is the first of The Final Chapters)."""
    finales = []
    while season and (
        season := next(
            (
                m
                for m in _related(season, "SEQUEL", graph, {"SPECIAL"})
                if (m.get("duration") or 0) > MIN_DURATION and m not in finales
            ),
            None,
        )
    ):
        finales.append(season)
    return finales


def _season_by_name(pool: list[Media], title: str, number: int, graph: _Graph) -> Media | None:
    """A season that following the sequels doesn't reach, as they fork or the first one has another name."""
    series = [m for m in pool if m["format"] in SEASON_FORMATS]
    others = [m for m in series if _score(m, title) < EXACT]
    if named := next((m for m in others if _names_season(m, title, number)), None):
        return named
    # "Be My Wife" is only the third season's name, and the second is its prequel
    for later in range(number + 1, number + 3):
        if named := next((m for m in others if _names_season(m, title, later)), None):
            return next(islice(_sole_prequels(named, graph), later - number - 1, None), None)
    # "Black Butler" has two sequels, so its series are counted by date
    listed = [m for m in series if _is_series_start(m) and (_headed(m, title) or _names_season(m, title, 2))]
    listed.sort(key=lambda m: _start_year(m) or 0)
    forked = any(len(_related(m, "SEQUEL", graph, MAIN_FORMATS)) > 1 for m in listed)
    return listed[number - 1] if forked and len(listed) >= number else None


def _nth_season(
    client: AniListClient, file: FileInfo, formats: list[str], *, found: bool = False
) -> AnimeInfo | None:
    """Find "Title Season N" by counting sequels, for seasons AniList names differently ("Clannad: After Story")."""
    if file.part or (file.season or 0) <= 1:
        return None
    number = file.season
    for pool in client.search(file.title, file.year, formats):
        # A title that is the exact name of a later season ("Show Arc" S03) needs no counting, but one the search
        # found numbers its own seasons ("Bleach: Thousand-Year Blood War" S02)
        graph = _Graph(pool, client.related)
        named = next((m for m in pool if _score(m, file.title) == EXACT and _depth(m, graph) > 1), None)
        if named and file.episode <= (named.get("episodes") or file.episode):
            # "The Prince of Tennis II" goes on into other entries, so it is no S05; "One Piece" holds all its seasons
            earlier = not found and _depth(named, graph) < number
            if not (earlier and len(main_series(pool, None, client.related, named) or []) > 1):
                return None if found else _to_info(named, file.episode, file)
        # Counted from the first season named like the title, whichever one the search ranks first
        seasons = main_series(pool, file.title, client.related) or []
        # A lone episode between seasons is no season
        listed = [s for s in _listed_seasons(seasons) if sum(m.get("episodes") or ONE_COUR for m in s) > 1]
        # and a file past the few of "Nanatsu no Taizai: Seisen no Shirushi" counts them as specials, as TV listings do
        if sum(m.get("episodes") or file.episode for m in (listed[number - 1 : number] or [[]])[0]) < file.episode:
            listed = [s for s in listed if sum(m.get("episodes") or ONE_COUR for m in s) > MAX_SPECIALS] or listed
        # Some count every entry ("Mushishi Zoku Shou 2" as S03)
        group = listed[number - 1] if len(listed) >= number else seasons[number - 1 : number]
        # and "KnY 2" is two entries, so the third season is not the third entry
        numbered = next(
            (s for s in seasons if _numbered_season(s, number) and not _of_a_later_title(s, seasons, number)), None
        )
        called = [] if numbered else [s for s in seasons if _called_season(s, number)]
        group = [s for s in seasons if s in called or (s in group and group[0] in called)] if called else group
        # An entry named as that season of the title outranks the count ("Monogatari Series: Second Season")
        others = (m for m in pool if m["format"] in SEASON_FORMATS and _score(m, file.title) < EXACT)
        explicit = next((m for m in others if _names_season(m, file.title, number)), None)
        group = [explicit] if explicit and explicit not in group else group
        # AniList splits some seasons in two, so one named "4th Season" is the fourth whatever its place
        named = explicit or numbered
        # A season split in two is numbered on from its first entry ("Stone Ocean Part 2" is S05E13 and on)
        if group and (not named or named in group):
            # or from the first season, as long as that lands in this one ("[HorribleSubs] Shingeki no Kyojin S3 - 38")
            passed = seasons[: seasons.index(group[0])] if group[0] in seasons else []
            before = sum(m.get("episodes") or 0 for m in passed)
            landed = 0 < before < file.episode and locate_episode(group, file.episode - before)
            finale = locate_episode([*group, *_finales(group[-1], graph)], file.episode)
            if located := locate_episode(group, file.episode) or finale or landed:
                return _to_info(*located, file)
        named = named or _season_by_name(pool, file.title, number, graph)
        if named and (not named.get("episodes") or file.episode <= named["episodes"]):
            return _to_info(named, file.episode, file)
    return None


def _formats(file: FileInfo) -> list[str]:
    if file.media_format == "TV":
        return ["TV", "TV_SHORT"]
    return [file.media_format] if file.media_format else DEFAULT_FORMATS


def _first(results: list[Media], file: FileInfo) -> Media:
    """The best match; a later season goes before its specials, which "Show Season 2" also matches."""
    if (file.season or 0) > 1 and not (file.part or file.media_format):
        seasons = [m for m in results if m["format"] in SEASON_FORMATS]
        named = [m for m in seasons if _names_season(m, file.title, file.season or 0)]
        # "White Album 2nd Season", not "White Album 2"
        named.sort(key=lambda m: not _numbered_season(m, file.season or 0))
        return next(iter(named or seasons), results[0])
    return results[0]


def _retry(
    client: AniListClient, file: FileInfo, changed: FileInfo, formats: list[str] | None = None
) -> AnimeInfo | None:
    """What the changed file resolves to, under the original's name."""
    try:
        info = _resolve_title(client, changed, formats) if formats else resolve(client, changed)
    except SkipUpdate:
        return None
    return replace(info, guessed_name=file.query)


def _number_in_title(client: AniListClient, file: FileInfo) -> AnimeInfo | None:
    """Find "Mob Psycho 100" for a title read as "Mob Psycho" episode 100; only an entry naming the number counts."""
    if file.season is not None or file.part:
        return None
    number = rf"\b{file.episode}\b"
    for pool in client.search(f"{file.title} {file.episode}", file.year, _formats(file)):
        for media in pool:
            if any(re.search(number, name or "") for name in media["title"].values()):
                log.info("Episode %s is part of the title: %s", file.episode, media_title(media))
                return _to_info(media, 1, file)
    return None


def _absolute_from_base(client: AniListClient, file: FileInfo) -> AnimeInfo | None:
    """Count from the first season when a folder's season doesn't fit the episode ("Show S3/Show - 38").

    An episode that fits the first season could belong to any season, so only a remapped one is taken.
    """
    if not file.folder_season or file.query == file.title or file.media_format:
        return None
    log.info("Episode %s doesn't fit %s, trying the title without its folder season", file.episode, file.query)
    info = _without_folder_season(client, file)
    return info if info and info.episode != file.episode else None


def _without_folder_season(client: AniListClient, file: FileInfo) -> AnimeInfo | None:
    """The whole show, for a season folder AniList has no entry for ("Rurouni Kenshin S02/" holds all 94 episodes)."""
    if not file.folder_season:
        return None
    return _retry(client, file, replace(file, season=None, part=None, folder_season=False))


def _without_year(client: AniListClient, file: FileInfo) -> AnimeInfo | None:
    """Search again without the year, which a folder gives for one cour ("Bleach (Cour 3) (2023)/Bleach - 38")."""
    return _retry(client, file, replace(file, year=None)) if file.year else None


def _depth(media: Media, graph: _Graph) -> int:
    """How many main seasons lead to this one, itself included."""
    # an OVA or movie between seasons is crossed, not counted
    return 1 + sum(prequel["format"] in SEASON_FORMATS for prequel in _sole_prequels(media, graph))


def _alternatives(file: FileInfo) -> list[str]:
    """Other searches for a title AniList doesn't find as written.

    AniList's search needs every word, so a season or part tacked on ("... BLOOM Season 3", "... Season 1 Part 1")
    or an English subtitle it lacks ("Grimgar Ashes and Illusions") finds nothing.
    """
    title, season, part = file.title, file.season or 0, file.part or 0
    texts = []
    if part:
        texts += [f"{title} Season {season}"] if season > 1 else []
        texts += [f"{title} Part {part}"] if part > 1 else []
    texts.append(title)
    if variant := {2: ("II", "nd"), 3: ("III", "rd"), 4: ("IV", "th")}.get(season):
        roman, suffix = variant
        texts.append(f"{title} {roman}")
        texts.append(f"{title} {season}{suffix} Season")
    if season > 1 and not part:
        texts.append(f"{title} S{season}")
    texts.append(_HONORIFIC.sub(r"\1 \2", title))  # AniList spells "Isekai Ojisan" as "Isekai Oji-san"
    texts.append(_TIMES.sub(TIMES_SIGN, title))  # and "Durarara X2 Ketsu" with a times sign
    if file.alt_title and len(file.alt_title.split()) > 1:
        texts.append(file.alt_title)
    if file.folder_title:
        texts.append(file.folder_title)
    # "Nekomonogatari (Shiro)": AniList may not name the bracketed word
    if file.alt_title and title.endswith(f" {file.alt_title}") and not file.media_format:
        texts.append(title[: -len(file.alt_title) - 1])
    if file.media_format:  # "Show Specials" is "Show. Special: Subtitle" on AniList
        texts.append(" ".join(_FORMAT_WORDS.sub(" ", title).split()))
    return [text for text in dict.fromkeys(texts) if text != file.query]


def _shortened(file: FileInfo) -> list[str]:
    """The title without its last or first words, searched when nothing is spelled like the whole of it."""
    title, texts = file.title, []
    words = title.split()
    # A shortened search finds the show's first entry or one of its extras, so it is no guess for a file that says which
    # nor for one without a number, a film or a one-off whose last words are all that tell it from the others
    named_film = file.media_format or file.unused_season or file.unnumbered or _MOVIE_NUMBER.search(title)
    for dropped in range(1, 0 if named_film else min(MAX_DROPPED_WORDS, len(words) - 2) + 1):
        shortened = " ".join(words[:-dropped])
        if len(re.findall(r"[^\W\d_]", shortened)) >= MIN_LETTERS:
            texts.append(shortened)
    # "Gintama 3 nen Z gumi Ginpachi sensei" is only "3-nen Z-gumi Ginpachi-sensei" on AniList, and
    # "Uma Musume Pretty Derby BNW no Chikai" only "Uma Musume: BNW no Chikai"; _variants checks the first word
    for dropped in range(1, len(words) - MIN_SUBTITLE_WORDS + 1):
        tail = " ".join(words[dropped:])
        if len(re.findall(r"[^\W\d_]", tail)) >= MIN_TAIL_LETTERS:
            texts.append(tail)
    return [text for text in dict.fromkeys(texts) if text != file.query]


def _tail_season(client: AniListClient, file: FileInfo, formats: list[str]) -> AnimeInfo | None:
    """Count the seasons of the show the title ends with ("Steel Ball Run: JoJo no Kimyou na Bouken - S06E05")."""
    first = fold_title(file.title.split()[0])
    for text in _shortened(file):
        info = _nth_season(client, replace(file, title=text), formats) if file.title.endswith(f" {text}") else None
        if info and first in fold_title(info.anime_name or ""):  # the entry still names the words before
            return replace(info, guessed_name=file.query)
    return None


def _respelled(client: AniListClient, file: FileInfo, formats: list[str]) -> AnimeInfo | None:
    """Resolve again under the spelling AniList uses, for a title nothing else found."""
    if file.respelled:
        return None
    spelled = []
    # Only the name that opens the title: "The Apothecary Diaries" has no possessive in it, and "Tennis II" is AniList's
    # own spelling: "Tenni's II" would only be respelled back to it, forever
    if re.match(r"[^\W\d_]{3,}s [^']+$", file.title) and not any(
        file.title in _all_names(m)
        for pool in client.search(file.title, file.year, _wider(formats, file))
        for m in pool
    ):
        spelled.append(replace(file, title=file.title.replace("s ", "'s ", 1)))
    closest = _closest(client, file, formats)
    # Nor is "Show x2" tried for a title that already has the times sign: _times_sign would turn it back, forever
    if closest and not (TIMES_SIGN in file.title and _TIMES.search(closest.title)):
        spelled.append(closest)
    for respelled in spelled:
        if info := _retry(client, file, replace(respelled, respelled=True)):
            return replace(info, absolute_episode=file.episode)
    return None


def _key(text: str) -> tuple[str, list[str]]:
    """A title as compared across spellings, and the numbers that must not differ ("Movie 2" is not "Movie 3")."""
    words = _FORMAT_WORDS.sub(" ", text).casefold()
    return fold_title(words), re.findall(r"\d+|\b(?:ii|iii|iv|vi{0,3}|ix)\b", words)


def _similarity(wanted: tuple[str, list[str]], name: str) -> float:
    """How alike two titles are spelled, from 0 to 1; the file's may also be the start of a longer one."""
    (text, numbers), (other, other_numbers) = wanted, _key(name)
    if not text or numbers != other_numbers:  # "Show Season 3" is no spelling of "Show"
        return 0
    if len(other) > len(text) >= MIN_PREFIX:
        # The whole of a title is a better match than the start of one
        return SequenceMatcher(None, text, other[: len(text)]).ratio() * 0.98
    return SequenceMatcher(None, text, other).ratio()


def _spelled_as_season(media: Media, file: FileInfo) -> str | None:
    """The title of an entry that is the file's season, spelled almost like the file's ("P-chan" is "Pii-chan")."""
    number = file.season or 0
    if number <= 1 or file.part or file.episode > (media.get("episodes") or file.episode):
        return None
    bases = (" ".join(base.split()).rstrip(" :-") for base in _season_bases(media, number))
    return next(
        (
            base
            for base in bases
            if _similarity(_key(file.title), base) >= SIMILAR_SEASON
            and _similarity(_key(file.query), f"{base} Season {number}") > SIMILAR
        ),
        None,
    )


def _closest(client: AniListClient, file: FileInfo, formats: list[str]) -> FileInfo | None:
    """The file under the AniList title spelled almost like its own, among the results for parts of the title.

    AniList's search needs every word as it spells it, so "Hai Settei" never finds "Haisettei", nor "Kyoujin"
    "Kyojin". A number that ends the title of a file without one is its episode ("Another Day 2").
    """
    words = file.title.split()
    drops = range(1, min(MAX_DROPPED_WORDS, len(words) - 1) + 1)
    parts = [" ".join(words[:-n]) for n in drops] + [" ".join(words[n:]) for n in drops]
    parts += [" ".join(words[:2]), " ".join(words[-2:])]  # a long title can be misspelled in the middle
    parts = [text for text in dict.fromkeys(parts) if len(re.findall(r"[^\W\d_]", text)) >= MIN_LETTERS]
    wanted = [(_key(file.title), None)]
    if file.unnumbered and len(words) > 1 and re.fullmatch(r"\d{1,2}", words[-1]):
        wanted.append((_key(" ".join(words[:-1])), int(words[-1])))
    formats = _wider(formats, file)
    best: tuple[tuple[float, bool], str, int | None] = ((SIMILAR, True), "", None)
    seasons: dict[int, str] = {}
    for start in range(0, len(parts), 3):
        client.prefetch([(text, file.year) for text in parts[start : start + 3]], formats)
        found = [
            m
            for text in parts[start : start + 3]
            for pool in client.search(text, file.year, formats)
            for m in _only_shorts(pool, file.title)
        ]
        for media, (key, episode) in ((m, w) for m in found for w in wanted):
            if episode and episode > (media.get("episodes") or 0):
                continue
            for name in _all_names(media):
                # Of two spelled as alike, the one of the file's format
                if (score := (_similarity(key, name), media["format"] == file.media_format)) > best[0]:
                    best = (score, name, episode)
            if base := _spelled_as_season(media, file):
                seasons[media["id"]] = base
    _, name, episode = best
    if not name and len(seasons) == 1:
        name = next(iter(seasons.values()))
    if not name or name == file.title:
        return None
    log.info("Closest AniList title to %r: %r", file.title, name)
    return replace(file, title=name, episode=episode, unnumbered=False) if episode else replace(file, title=name)


def _wider(formats: list[str], file: FileInfo) -> list[str]:
    """The formats to search for an OVA or a special: AniList files the same kind of extra under any of them."""
    extras = EXTRA_FORMATS if file.media_format in EXTRA_FORMATS[:2] else []
    return [*formats, *(f for f in extras if f not in formats)]


def _variants(client: AniListClient, file: FileInfo, formats: list[str], texts: list[str]) -> list[Media]:
    """The results of the first other search that finds an entry naming it, one at a time."""
    first = next((w for w in file.title.split() if w.casefold() not in ARTICLES), file.title)
    formats = _wider(formats, file)
    for text in texts:
        user_list, everything = (_only_shorts(p, file.title) for p in client.search(text, file.year, formats))
        other_name = text == file.alt_title
        # A tail of the title must be whole words of the entry's title, which must still carry the first word
        tail = not other_name and file.title.endswith(f" {text}")
        pool = [
            m
            for m in _choose(user_list, everything, text)
            if (_score(m, text) or (other_name and _has_words(m, text)))
            and (not tail or (_names(m, first) and _has_phrase(m, text)))
        ]
        if not file.media_format:
            pool.sort(key=lambda m: m["format"] not in SEASON_FORMATS)
        # A search without the season finds some season of the show, so count the seasons that lead there
        if pool and (file.season or 0) > 1 and not file.part and text != file.folder_title:
            graph = _Graph([*user_list, *everything], client.related)
            explicit = text != file.title and _names_season(pool[0], file.title, file.season)
            if not explicit and _depth(pool[0], graph) != file.season:
                continue
        if pool:
            log.info("Found by searching %r instead of %r", text, file.query)
            return pool
    return []


def _by_absolute(client: AniListClient, file: FileInfo, formats: list[str]) -> AnimeInfo | None:
    """Place the number across all seasons that the name gives beside the episode's own ("S02E12 (063)")."""
    user_list, everything = client.search(file.title, file.year, formats)
    pools = [_choose(user_list, everything, file.title)]
    if user_list:
        pools.append(everything)
    for pool in pools:
        if located := locate_episode(main_series(pool, file.title, client.related), file.absolute or 0):
            season, relative = located
            log.info(
                "Absolute episode %s corresponds to episode %s of %s", file.absolute, relative, media_title(season)
            )
            return _to_info(season, relative, file)
    return None


def _by_arc(client: AniListClient, file: FileInfo, formats: list[str]) -> AnimeInfo | None:
    """Resolve "Show Arc" for a file in "Season 2 - Arc/", whose numbering goes on into the arc's later entries.

    The season of the folder is dropped, and an entry that doesn't name the arc is no answer.
    """
    arced = replace(file, title=f"{file.title} {file.arc}", season=None, part=None, arc=None)
    if not (info := _retry(client, file, arced, formats)):
        return None
    found = [
        m for pool in client.search(arced.query, arced.year, formats) for m in pool if m["id"] == info.anime_id
    ]
    named = (
        _names(found[0], file.arc) if found else fold_title(file.arc or "") in fold_title(info.anime_name or "")
    )
    return info if named else None


def _stems(media: Media) -> set[str]:
    return {
        fold_title(re.sub(r"\(?\b(?:19|20)\d\d\b\)?|\((?:TV|OVA|ONA)\)", "", name))
        for name in media["title"].values()
        if name
    }


def _start_year(media: Media) -> int | None:
    return (media.get("startDate") or {}).get("year")


def _pinned_by_year(season: Media, first: Media, file: FileInfo) -> bool:
    """Whether the file's year names `season`, which began that year, and not the earlier `first` season.

    Only for a file that doesn't name a season and whose episode fits the season, so a year that merely repeats
    the show's first year, or an absolute number, finds the first season as before.
    """
    return bool(
        file.year
        and _start_year(season) == file.year
        and (_start_year(first) or file.year) < file.year
        and file.episode <= (season.get("episodes") or file.episode)
    )


def _same_title(media: Media, first: Media, title: str) -> bool:
    """Whether another edition has the file's title, apart from its year ("Show (2024)")."""

    def bases(entry: Media) -> set[str]:
        year = re.compile(rf"\(?\b{_start_year(entry)}\b\)?|\(TV\)")
        return {fold_title(year.sub("", name)) for name in entry["title"].values() if name}

    folded = fold_title(unicodedata.normalize("NFKC", title))
    # A file can shorten the title ("Ranma"), so the editions are compared with each other
    wanted = {folded} if folded in map(fold_title, _all_names(first)) else bases(first)
    # "Spice and Wolf: Merchant ..." is "Spice and Wolf (2024)" too, but "Fullmetal Alchemist: Brotherhood" is itself
    dated = _headed(media, title) and any(
        fold_title(name) == f"{folded}{_start_year(media)}" for name in _all_names(media)
    )
    return dated or bool(wanted & bases(media))


def _followed(media: Media, episode: int) -> int:
    """How surely the user is on this entry: 2 when watching it, 1 when it was paused just before the episode."""
    entry = media.get("mediaListEntry")
    paused = (
        isinstance(entry, dict) and entry.get("status") == Status.PAUSED and entry.get("progress") == episode - 1
    )
    return 2 if _watching(media) else int(paused)


def _remake(first: Media, title: str, file: FileInfo, graph: _Graph) -> AnimeInfo | None:
    """Another series of the same title, when nothing in the file tells them apart ("Ranma - 05").

    The one the user is watching, else the newest that has the episode.
    """
    if (
        file.year
        or (file.season or 0) > 1
        or file.part
        or file.media_format
        or first["format"] not in SEASON_FORMATS
    ):
        return None
    others = [
        m
        for m in _related(first, "ALTERNATIVE", graph, MAIN_FORMATS)
        if _is_series_start(m)
        and _same_title(m, first, title)
        and (m["format"] == "TV" or first["format"] != "TV")
    ]
    if not others:
        return None
    editions = [
        ((_followed(*located), _start_year(m) or 0), m is not first, located)
        for m in [first, *others]
        if (located := locate_episode(main_series([], None, graph.fetch, m), file.episode))
    ]
    (followed, _), other, located = max(editions, key=itemgetter(0), default=((0, 0), False, None))
    if not (followed or other):
        return None
    log.info("Several series of that title, taking %s", media_title(located[0]))
    return _to_info(*located, file)


def _longer_match(results: list[Media], first: Media, file: FileInfo) -> Media | None:
    """An entry with the same name and format that is long enough ("Show (2006)" has 14 episodes, "Show (2009)" 28).

    Or the series named like a one-off the search ranks first ("Show", a special, before "Show (TV)").
    """
    # Two arcs can share an exact season alias ("Link Click Season 3"), but only one has episode 12.
    if (file.season or 0) > 1 and not (file.part or file.media_format) and _score(first, file.query) == 2:
        matches = [
            m
            for m in results
            if m["format"] == first["format"]
            and (m.get("episodes") or 0) >= file.episode
            and _score(m, file.query) >= 2
        ]
        if len(matches) == 1:
            return matches[0]
    one_off = first["format"] not in SEASON_FORMATS or first.get("episodes") == 1
    series = SEASON_FORMATS if one_off else ()
    return next(
        (
            m
            for m in results
            if m is not first
            and (m["format"] == first["format"] or m["format"] in series)
            and _stems(m) & _stems(first)
            and (m.get("episodes") or 0) >= file.episode
        ),
        None,
    )


def _unlisted_season(client: AniListClient, info: AnimeInfo, file: FileInfo) -> bool:
    """Whether the file's season is one that only TV listings have, of a show AniList keeps as one long entry.

    AniList's own numbering goes first, so "Bleach S02E03" is of the second entry, "Bleach: Sennen Kessen-hen". But
    "One Piece S21E05" is no episode 5, and "Naruto S03E10" is not of the third entry, "Boruto". A number too high for
    the season is counted from the first episode ("One Piece S21E896"), as is one that was already placed so.
    """
    number = file.season or 0
    media = client.related([info.anime_id]).get(info.anime_id) if number > 1 and not file.part else None
    if not media or info.episode != file.episode or media["format"] not in MAIN_FORMATS:
        return False
    if _names_season(media, file.title, number):
        return False
    graph = _Graph([media], client.related)
    earlier = [*_sole_prequels(media, graph)]
    if _numbered_season(media, number) and not _of_a_later_title(media, earlier[::-1], number):
        return False
    # "Naruto Shippuden S02" is not the second entry, though that is "Naruto Shippuden"
    named = _score(media, file.title) < EXACT and any(n.startswith(fold_title(file.title)) for n in _titles(media))
    if named and _depth(media, graph) == number:
        return False
    if any((m.get("episodes") or 0) > LONG_RUNNING for m in earlier):
        return True
    long_running = (media.get("episodes") or LONG_RUNNING + 1) > LONG_RUNNING
    return long_running and _depth(media, graph) < number and file.episode <= LISTED_SEASON * (number - 1)


def resolve(client: AniListClient, file: FileInfo) -> AnimeInfo:
    """Search AniList for a file's anime, preferring the user's list.

    Args:
        client (AniListClient): AniList access.
        file (FileInfo): The parsed path.

    Returns:
        AnimeInfo: The entry and the file's episode relative to it.

    Raises:
        SkipUpdate: If nothing matches the title, or the season or an absolute episode fits no entry.
    """
    info = _resolve(client, file)
    if _unlisted_season(client, info, file):
        raise SkipUpdate(
            f"AniList has no season {file.season} of {info.anime_name} to count episode {file.episode} in."
        )
    return info


def _resolve(client: AniListClient, file: FileInfo) -> AnimeInfo:
    # A part past a later season is the story arc ("JoJo's Bizarre Adventure Part 7: Steel Ball Run S06E05")
    # and the first part of a later season is found like the season
    if file.part and file.season and (1 < file.season < file.part or file.part == 1 < file.season):
        file = replace(file, part=None)
    formats = _formats(file)
    if file.absolute and file.absolute != file.episode and (info := _by_absolute(client, file, formats)):
        return info
    # "Show 2nd Season Part 2 S01E05" and the film "Show Part I: Subtitle" are named in full
    if (file.part or (file.season and file.unnumbered)) and _spelling(file.spelled) != _spelling(file.query):
        pool = client.search(_bare(file.spelled), None, DEFAULT_FORMATS)[1] if file.spelled else []
        if named := _spelled_so(pool, file):
            return _to_info(named, file.episode, file)
    # "Digimon Adventure 02 The Beginning (2023)" and "Golgo 13 (1983)": the number is the title's
    if not file.unnumbered and re.search(rf"\b0*{file.episode}\s+\S", file.spelled):
        film = replace(file, episode=1, unnumbered=True)
        pool = client.search(_bare(file.spelled), None, DEFAULT_FORMATS)[1]
        if (named := _spelled_so(pool, film)) and named["format"] == "MOVIE":
            return _to_info(named, 1, file)
    if file.arc and (info := _by_arc(client, file, formats)):
        return info
    # "Show S2/Show - 13" counted from the first season lands in a later one; else it is the folder's own number.
    # A file without a title ("Show Part 2/E12 - Welcome") is numbered within its folder.
    if not file.untitled and (info := _absolute_from_base(client, file)):
        return info
    return _resolve_title(client, file, formats)


def _after_earlier_parts(first: Media, file: FileInfo, graph: _Graph) -> int | None:
    """The episode of a part whose files number on from the season's earlier parts ("S02E14" in "Part 2")."""
    offset, cursor = 0, first
    for _ in range(file.part - 1):
        if len(earlier := [p for p in _related(cursor, "PREQUEL", graph) if p["format"] in SEASON_FORMATS]) != 1:
            return None
        cursor = earlier[0]
        offset += cursor.get("episodes") or 0
    return file.episode - offset if file.episode > offset else None


def _linked_part(first: Media, file: FileInfo, results: list[Media], graph: _Graph) -> Media | None:
    """The part the file names, when the search found the show without it ("Spy x Family Part 2" has a times sign).

    The entry found stays when no part of the show is named so; None if it isn't even of the file's season.
    """

    def named(media: Media) -> bool:
        return any(_has_phrase(media, f"{word} {file.part}") for word in ("Part", "Cour"))

    number = file.season or 1
    if (file.part or 0) < 2 or first["format"] not in SEASON_FORMATS:
        return first
    # "Re Zero Season 2 Part 2" finds its "Break Time" shorts first
    if not _is_series_start(first) and _score(first, file.title) <= 1:
        first = next((m for m in results if _is_series_start(m) and named(m)), first)
    if named(first) and (number == 1 or _numbered_season(first, number)):
        return first
    of_season = number == 1 or _names_season(first, file.title, number)
    if of_season:
        start = _first_season(first, graph, file.title, SEASON_FORMATS) if number == 1 else first
        parts = (main_series(results, file.title, graph.fetch, start) or [])[file.part - 1 :]
        # "Fate Zero Part 2" is its second season: a season of one cour has no parts
        one_cour = 0 < (start.get("episodes") or 0) <= ONE_COUR
        if not file.season and one_cour and parts and _numbered_season(parts[0], file.part):
            return parts[0]
        if number == 1 or (parts and named(parts[0])):
            return parts[0] if parts and named(parts[0]) else first
    # "Food Wars S03 Part 2" is "The Third Plate: Totsuki Train Arc", so the seasons are counted; and "JoJo S02 Part 2"
    # finds "Stone Ocean Part 2", of the fifth
    seasons = main_series(results, file.title, graph.fetch) or []
    group = next(iter(_listed_seasons(seasons)[number - 1 :]), [])
    group = group + _finales(group[-1], graph) if group else group
    numbered = next((m for m in seasons if _numbered_season(m, number)), None)
    counted = len(group) >= file.part and (not numbered or numbered in group)
    if counted and (first in seasons if named(first) else first in seasons[:1] + group):
        return first if named(first) and first in group else group[file.part - 1]
    return first if of_season or first in group else None


def _continued(first: Media, file: FileInfo, graph: _Graph) -> AnimeInfo | None:
    """The entry named by the title when the file's numbering goes on from its prequels ("Ketsu [28]" is episode 4)."""
    offset = 0
    for cursor in _sole_prequels(first, graph):
        if cursor["format"] not in SEASON_FORMATS:
            continue
        if not cursor.get("episodes"):
            return None
        offset += cursor["episodes"]
        if 0 < file.episode - offset <= first["episodes"]:
            log.info("Episode %s goes on from the earlier seasons of %s", file.episode, media_title(first))
            return _to_info(first, file.episode - offset, file)
    return None


def _times_sign(client: AniListClient, file: FileInfo, formats: list[str]) -> AnimeInfo | None:
    """Resolve "Show X2 Ketsu" again as "Show <times sign>2 Ketsu", when the first search found only a one-off."""
    if not _TIMES.search(file.title):
        return None
    return _retry(client, file, replace(file, title=_TIMES.sub(TIMES_SIGN, file.title)), formats)


def _after_series(client: AniListClient, file: FileInfo, ova: Media | None = None) -> AnimeInfo | None:
    """The only OVA of a show, numbered on from its last episode ("Show - 14" or "Show - 14 (OVA)" after 13)."""
    if (file.season or 1) > 1 or file.part or file.media_format not in {None, "OVA"}:
        return None
    for pool in client.search(file.title, file.year, DEFAULT_FORMATS):
        series = [m for m in pool if m["format"] in SEASON_FORMATS and _score(m, file.title) == EXACT]
        series.sort(key=lambda m: _start_year(m) or 0)
        ovas = [ova] if ova else [m for m in pool if m["format"] == "OVA" and _names(m, file.title)]
        if not series or len(ovas) != 1 or not series[0].get("episodes"):
            continue
        if 0 < (relative := file.episode - series[0]["episodes"]) <= (ovas[0].get("episodes") or 0):
            return _to_info(ovas[0], relative, file)
    return None


def _act(client: AniListClient, file: FileInfo) -> AnimeInfo | None:
    """The episode an act is on AniList ("Mega Evolution - Act II" is the second of "Mega Evolution")."""
    match = _ACT.search(file.title) if file.unnumbered else None
    if not match:
        return None
    number = ROMAN.get(match["n"].upper()) or int(match["n"])
    info = _retry(client, file, replace(file, title=file.title[: match.start()], episode=number, unnumbered=False))
    return info if info and info.episode == number else None


def _numbered_extra(results: list[Media], file: FileInfo) -> AnimeInfo | None:
    """The one-episode OVA or special that AniList names after the number ("... Episode 13") of a file past the series."""
    number = re.compile(rf"(?<![\d.])episode\s*{file.episode}(?![\d.])", re.IGNORECASE)
    for media in results:
        if (
            media["format"] in SINGLE_FORMATS
            and media.get("episodes") == 1
            and any(number.search(name) for name in _all_names(media))
        ):
            log.info("Number %s is an episode of its own on AniList: %s", file.episode, media_title(media))
            return _to_info(media, 1, file)
    return None


def _movie_series(first: Media, file: FileInfo, graph: _Graph) -> AnimeInfo | None:
    """The Nth film of a series of one-episode films numbered like episodes ("Heaven's Feel - 02" is the second)."""
    # "Kizumonogatari II - Nekketsu-hen" names its film, so its default episode 1 is no count
    if first["format"] != "MOVIE" or first.get("episodes") != 1 or file.season or file.part or file.unnumbered:
        return None
    if (file.episode == 1 and _score(first, file.title) == EXACT) or (
        file.alt_title and _names(first, file.alt_title)
    ):
        return None
    earlier = takewhile(lambda film: film["format"] == "MOVIE", _sole_prequels(first, graph))
    films, seen = [*reversed(list(earlier)), first], {first["id"]}
    # The search may rank an earlier film first, so the later ones are followed too
    while len(films) < file.episode:
        later = [s for s in _related(films[-1], "SEQUEL", graph) if s["format"] == "MOVIE" and s["id"] not in seen]
        if len(later) != 1:
            break
        films.append(later[0])
        seen.add(later[0]["id"])
    if file.episode > len(films):
        return None
    film = films[file.episode - 1]
    log.info("Number %s is film %s of the series", file.episode, media_title(film))
    return _to_info(film, 1, file)


def _parts_are_episodes(first: Media, file: FileInfo) -> bool:
    """Whether "Side Story - Part 2" is the second episode of a short OVA or film, which AniList does not split."""
    if not file.part or file.episode != 1 or file.season or first["format"] in SEASON_FORMATS:
        return False
    return file.part <= (first.get("episodes") or 0) and not _has_phrase(first, f"Part {file.part}")


def _fit(results: list[Media], first: Media, file: FileInfo, graph: _Graph) -> AnimeInfo | None:
    """The entry for the file when its episode fits the best result, a remake of it or its part; else None."""
    if film := _movie_series(first, file, graph):
        return film
    if file.media_format in SINGLE_FORMATS and first.get("episodes") == 1:  # "Show - 14 (Special)" is its only one
        # unless another entry of the show has that many: "Show SP4" is the fourth of "Show Specials", and
        # "Show SP1" the first of them when they are named like the show and nothing more
        wanted = _key(file.title)
        longer = next(
            (
                m
                for m in results
                if not file.unnumbered
                and (m.get("episodes") or 0) >= max(file.episode, 2)
                and (_score(m, file.title) if file.episode > 1 else any(_key(n) == wanted for n in _all_names(m)))
            ),
            None,
        )
        return _to_info(longer, file.episode, file) if longer else _to_info(first, 1, file)
    if _parts_are_episodes(first, file):
        return _to_info(first, file.part, file)
    if not (first.get("episodes") and file.episode > first["episodes"]):
        return _to_info(first, file.episode, file)
    if longer := _longer_match(results, first, file):
        return _to_info(longer, file.episode, file)
    relative = _after_earlier_parts(first, file, graph) if file.part else None
    return _to_info(first, relative, file) if relative and relative <= first["episodes"] else None


def _with_alt_title(results: list[Media], file: FileInfo) -> list[Media]:
    """An entry titled "Title (Other)" after the file's own name and bracketed one goes first ("Nekomonogatari (Black)")."""
    if not file.alt_title:
        return results
    named = next((m for m in results if _score(m, f"{file.title} {file.alt_title}") == EXACT), None)
    # "Show Movie 01 - Subtitle", "Show OVA - Subtitle": the film or OVA that carries the subtitle
    if not named and file.media_format and _is_subtitle(file.alt_title):
        named = next((m for m in results if _has_phrase(m, file.alt_title)), None)
    return _to_front(results, named)


def _plainly_named(results: list[Media], file: FileInfo) -> list[Media]:
    """The film or OVA named like the show and nothing more goes first ("Show the Movie" before "Show: Reboot")."""
    if not file.media_format:
        return results
    wanted = _key(file.title)
    plain = [m for m in results if any(_key(n) == wanted for n in _all_names(m))]
    # "Show\N{FULLWIDTH ASTERISK} OVA" is of the second season
    words = " ".join(file.title.casefold().split())
    same = [
        m
        for m in plain
        if any(" ".join(_FORMAT_WORDS.sub(" ", n).casefold().split()) == words for n in _all_names(m))
    ]
    # and "Show OVA" goes before another show that is an OVA itself
    same.sort(key=lambda m: (media_title(m) or "").casefold() != f"{words} {file.media_format}".casefold())
    return _to_front(results, next(iter(same if (file.season or 1) == 1 and same else plain), None))


def _is_subtitle(text: str) -> bool:
    return len(text.split()) > 1 or len(text) >= MIN_LETTERS


def _by_subtitle(client: AniListClient, file: FileInfo, results: list[Media], formats: list[str]) -> list[Media]:
    """Search the subtitle of a film, OVA or special on its own when no result for the show carries it."""
    alt = file.alt_title
    if not (file.media_format and alt and _is_subtitle(alt)) or any(_has_phrase(m, alt) for m in results):
        return results
    first = next((w for w in file.title.split() if w.casefold() not in ARTICLES), file.title)
    found = [m for m in client.search(alt, file.year, formats)[1] if _has_phrase(m, alt) and _names(m, first)]
    return [*found, *results]


def _of_that_year(results: list[Media], first: Media, file: FileInfo) -> Media | None:
    """The entry named like the title that began in the file's year, when the best result began in another.

    "Black Rock Shooter (2010)" is the OVA of 2010, though the series of 2012 is named the same.
    """
    if not file.year or (file.season or 0) > 1 or file.part or _start_year(first) == file.year:
        return None
    # "Show Movie 04 (2003)": a film or an OVA is dated by its own release
    dated = [m for m in results if _start_year(m) == file.year]
    if file.media_format in SINGLE_FORMATS and len(dated) == 1:
        return dated[0]
    return next(
        (
            m
            for m in results
            if _start_year(m) == file.year
            and fold_title(file.title) in _stems(m)
            and file.episode <= (m.get("episodes") or file.episode)
        ),
        None,
    )


def _shorter_title(
    client: AniListClient, file: FileInfo, formats: list[str], results: list[Media]
) -> AnimeInfo | None:
    """The show named by the title's first words, when the results only resemble the title and hold no such episode.

    "Air Gear Trick 12" finds only "Air Gear: Special Trick", a one-off.
    """
    if file.media_format or any(_score(m, file.title) for m in results):
        return None
    words = file.title.split()
    for dropped in range(1, min(MAX_DROPPED_WORDS, len(words) - 1) + 1):
        shortened = " ".join(words[:-dropped])
        if len(re.findall(r"[^\W\d_]", shortened)) < MIN_LETTERS:
            break
        if info := _retry(client, file, replace(file, title=shortened), formats):
            # Fewer words and another number as well would be two guesses
            return info if info.episode == file.episode else None
    return None


def _series_first(results: list[Media], file: FileInfo) -> list[Media]:
    """An episode is of the series "JoJo no Kimyou na Bouken (TV)", not of the OVA "JoJo no Kimyou na Bouken"."""
    if file.media_format or file.unnumbered or not results or results[0]["format"] in SEASON_FORMATS:
        return results
    title = fold_title(file.query)
    return _to_front(results, next((m for m in results if m["format"] in TV_FORMATS and title in _stems(m)), None))


def _spelling(title: str) -> str:
    """A title with its signs, less what a filename can't hold or writes otherwise."""
    title = re.sub(r"\s+-\s+|[<>:\"/\\|?*]", " ", title.replace("\N{RIGHT SINGLE QUOTATION MARK}", "'"))
    return " ".join(title.casefold().split())


def _bare(title: str) -> str:
    return re.sub(r"\s*\([^)]*\)$", "", title)


def _spelled_so(results: list[Media], file: FileInfo) -> Media | None:
    """The only entry titled just as the file writes it, signs and all ("Gintama\N{DEGREE SIGN}", "Show (TV)")."""
    if not file.spelled or (file.folder_season and not file.untitled):
        return None
    # "Show (Movie)" is a title, and "Show (BD 1080p)" isn't
    for spelled in dict.fromkeys((_spelling(file.spelled), _spelling(_bare(file.spelled)))):
        same = [m for m in results if any(_spelling(n) == spelled for n in m["title"].values() if n)]
        if len(same) == 1:
            fits = file.episode <= (same[0].get("episodes") or file.episode)
            series = [_spelling(_bare(n)) for m in results if m["format"] in TV_FORMATS for n in _all_names(m)]
            # "Arslan Senki - 05" is of the series, though the title is the OVA's
            one_off = same[0]["format"] not in SEASON_FORMATS and not (file.media_format or file.unnumbered)
            return same[0] if fits and not (one_off and spelled in series) else None
    return None


def _resolve_title(  # ruff: ignore[too-many-return-statements]
    client: AniListClient, file: FileInfo, formats: list[str]
) -> AnimeInfo:
    user_list, everything = client.search(file.query, file.year, formats)
    results = _choose(
        user_list,
        everything,
        file.query,
        series=not file.media_format,
        marks=file.marks,
    )
    results = _series_first(results, file)
    results = _with_alt_title(_by_subtitle(client, file, _plainly_named(results, file), formats), file)
    if not results and (others := [f for f in _wider(formats, file) if f not in formats]):
        results = [
            m for m in _choose(*client.search(file.query, file.year, others), file.query) if _score(m, file.query)
        ]
    results = _related_to_title(results, file)
    spelled = _spelled_so(results, file)
    # "Show Season 2" can match only the specials of the second season
    later_season = (file.season or 0) > 1 and not (file.part or file.media_format)
    no_season = later_season and not any(m["format"] in SEASON_FORMATS for m in results)
    # AniList's search ignores "Season", so "JoJo Season 6" finds the story arc "JoJo Part 6": count the seasons
    number = file.season or 0
    parts = (
        bool(results)
        and later_season
        and not spelled
        and not any(_names_season(m, file.title, number) for m in results)
    )
    # and "Diamond no Ace Season 2" finds the second season of "act II"
    parts = parts and (
        any(_names_part(m, file.title, number) for m in results) or any(_season_bases(m, number) for m in results)
    )
    counted = not results or (no_season and not spelled)
    # "Durarara Season 2" finds every "Durarara!!x2" season, and counting tells which comes first
    if (
        later_season
        and not (counted or parts or spelled)
        and not _score(first := _first(results, file), file.query)
    ):
        info = None if _names_season(first, file.title, number) else _nth_season(client, file, formats, found=True)
        if info and info.anime_id in {m["id"] for m in results}:
            return info
    if (counted or parts) and (info := _nth_season(client, file, formats, found=not counted)):
        log.info("Season %s found by counting sequels: %s", file.query, info.anime_name)
        return info
    # "Ranma 1/2 (2024) 3rd Season": the year identifies the remake, not the season's air date.
    if not results and later_season and file.year:
        undated = _choose(*client.search(file.query, None, formats), file.query, series=True)
        results = [
            m
            for m in undated
            if m["format"] in SEASON_FORMATS
            and (_start_year(m) or file.year) >= file.year
            and _names_season(m, file.title, number)
        ]
    guessed = not results
    results = results or _variants(client, file, formats, _alternatives(file))
    if not results:
        # A title spelled almost like the file's goes before one that only shares its first or last words
        if info := _respelled(client, file, formats):
            return info
        results = _variants(client, file, formats, _shortened(file))
    if not results:
        if info := (
            _absolute_from_base(client, file) or _tail_season(client, file, formats) or _act(client, file)
        ):
            return info
        raise SkipUpdate(f"Couldn't find an anime from this title! ({file.query}). Is it in your list?")

    first = _first(results, file)
    # "Fairy Tail (2018)" is how AniList names that series, not a later season of "Fairy Tail"
    dated = (
        not ((file.season or 0) > 1 or file.part)
        and file.year
        and next((m for m in results if _score(m, f"{file.title} ({file.year})") == EXACT), None)
    )
    dated = dated or _of_that_year(results, first, file)
    first = dated or first
    graph = _Graph([*everything, *results], client.related)
    part = _linked_part(first, file, results, graph)
    if guessed and not part:
        # "Overlord S02 Part 2" is all of the second season on AniList, not the first
        if info := _retry(client, file, replace(file, part=None)):
            return info
        raise SkipUpdate(f"Couldn't find that season! ({file.query}).")
    first = part or first
    seasons = _season_formats(first)
    if spelled and not _watching(first):
        first = spelled
    elif not (dated or (file.season or 0) > 1 or file.part) and first["format"] in seasons:
        # AniList may rank a later season first; the user's list can lack the ones between
        started = first
        first = _first_season(
            first, graph, file.title, seasons, lambda m: _watching(m) or _loses_marks(m, graph, file.marks)
        )
        # "One Punch Man (2025) - 05" is the season that began in 2025, not the first season of the show
        # and "Berserk" is the series of 2016, not the "Golden Age Arc" before it
        renamed = _score(started, file.title) == EXACT > _score(first, file.title)
        if renamed or _pinned_by_year(started, first, file):
            first = started
    if remake := _remake(first, _bare(file.spelled) if spelled else file.title, file, graph):
        return remake
    if info := (
        _fit(results, first, file, graph)
        or _absolute_from_base(client, file)
        or (later_season and _nth_season(client, file, formats, found=True))
    ):
        log.info("Final guessed anime: %s", info.anime_name)
        return info

    if first["format"] == "OVA" and file.media_format and (info := _after_series(client, file, first)):
        return info

    # The episode exceeds the season, so it is probably absolute. The user's list may lack some seasons.
    pools = [results] if results is everything else [results, everything]
    if file.year:
        # A year drops the earlier seasons of the chain, which the walk back needs
        undated = client.search(file.query, None, formats)[1]
        pools = [pool + [m for m in undated if m not in pool] for pool in pools]
    # With a season or part the numbering goes on from that entry, not from the first season
    title = None if file.season or file.part else file.title
    named = first if file.season or file.part else None  # the numbering goes on into the sequels of that entry
    for pool in pools:
        if located := locate_episode(main_series(pool, title, client.related, named), file.episode):
            season, relative = located
            if title and not _names(season, title):  # a title that names one season doesn't count on into the next
                continue
            if file.season and season is not first and not _names(season, file.title):
                continue  # nor does a season's own numbering go on into a differently named entry
            info = _to_info(season, relative, file)
            log.info("Final guessed anime: %s", info.anime_name)
            log.info("Absolute episode %s corresponds to episode: %s", file.episode, relative)
            return info
    if info := (
        _continued(first, file, graph)
        or _numbered_extra(results, file)
        or _times_sign(client, file, formats)
        or _without_year(client, file)
        or _number_in_title(client, file)
        or _without_folder_season(client, file)
        or _shorter_title(client, file, formats, results)
        or _after_series(client, file)
    ):
        return info
    raise SkipUpdate(f"No valid seasons found for '{file.query}'.")


def refresh(client: AniListClient, info: AnimeInfo, anime_id: int | None = None) -> AnimeInfo:
    """Re-read an entry from AniList, for missing episode counts or a corrected ID.

    Args:
        client (AniListClient): AniList access.
        info (AnimeInfo): The current info; what the entry does not say is kept.
        anime_id (int | None): The entry to switch to; defaults to the current one.

    Returns:
        AnimeInfo: The info with entry-level fields replaced.
    """
    target = anime_id or info.anime_id
    media = client.media_by_id(target)
    entry = media_entry(media)

    progress, status = (entry["progress"], Status(entry["status"])) if entry else (None, None)

    return replace(
        info,
        anime_id=media["id"],
        mal_id=media.get("idMal"),
        cover=media_cover(media),
        anime_name=media_title(media),
        current_progress=progress,
        current_status=status,
        total_episodes=media.get("episodes"),
    )
