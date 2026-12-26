"""Turn a media path into a title, episode, year and format: the filename first, then its folders for a title."""

import logging
import re
from dataclasses import dataclass, replace
from functools import lru_cache

from .errors import ParseError
from .models import FileInfo
from .release import Release, fold_title, is_extra_folder, parse_release, prepare

log = logging.getLogger(__name__)

# "Studio Ghibli - Movie 00 - Nausicaa": the film's own title comes after the number
# and so does an OVA's or a special's: "Show OVA - Brother, Sister, Lover", "Show SP4 - At Work"
_MOVIE_SUBTITLE = re.compile(
    r"\b(?:Movie\s*(?:-\s*)?#?\d{1,2}|(?:OVA|OAD|ONA|Specials?|SP)\s*\d{0,2})(?:\s*\(\d{4}\))?\s*-\s*"
    r"(?P<subtitle>[^\W\d_][^\[\(]+)",
    re.IGNORECASE,
)


_PACK_WORDS = re.compile(
    r"\b(?:complete|collection|batch|final|season|series|bd|bluray|dub|dual)\b", re.IGNORECASE
)

# A folder that only sorts the files ("Show/Series/" next to "Show/OVA/"), never the show's name
_GENERIC_FOLDER = re.compile(r"Series|TV|Anime|Episodes?|Videos?", re.IGNORECASE)
_ARC_FOLDER = re.compile(r"Season\s*\d{1,2}\s*(?:\(Part[^)]*\))?\s*-?\s*(?P<arc>[^\W\d_][^\[\(]*)", re.IGNORECASE)

# Everything before the episode; a season above 1 numbers the show's seasons, so the title before it is not the entry's
_SPELLED_TITLE = re.compile(
    r"(?:\[[^\]]*\]\s*)*(?P<title>[^\[]+?)(?P<episode>\s+-\s+(?:S0?1)?E?\d{1,4}(?:v\d)?\b.*|\s+(?:-\s+)?(?:S0?1E|Episode\s+)\d+\b.*)?"
    r"(?:\s*\[[^\]]*\])*(?:\.\w{2,4})?",
    re.IGNORECASE,
)


@dataclass(slots=True)
class _Details:
    """Season, part, year and format, filled from the filename first and the folders after."""

    season: int | None = None
    part: int | None = None
    year: int | None = None
    media_format: str | None = None
    spelled: str = ""  # the name of the folder that gives the title, unless a later season is inside it

    def fill_from(self, release: Release) -> None:
        if self.season is None:
            self.season = release.season
        self.part = self.part or release.part
        self.year = self.year or release.year
        self.media_format = self.media_format or release.media_format


def _split_path(path: str) -> list[str]:
    """Split on separators, but not inside brackets ("[720p/MKV]") or spaced out ("Title / Other title")."""
    parts, depth, start = [], 0, 0
    original = path
    path = path.replace("\\", "/")
    for i, char in enumerate(path):
        if char in "[({":
            depth = 1
        elif char in "])}":
            depth = 0
        elif char == "/" and not depth and not (path[i - 1 : i].isspace() and path[i + 1 : i + 2].isspace()):
            # A fraction in a stream title ("Ranma 1/2 - 03"), not a numeric directory.
            if original.startswith(" 1/2 ", i - 2) and not re.search(r"\bSeason 1$", path[start:i], re.IGNORECASE):
                continue
            parts.append(path[start:i])
            start = i + 1
    return [*parts, path[start:]]


@lru_cache(maxsize=128)
def _parse_folder(name: str) -> Release:
    return parse_release(name, folder=True)


def _title_from_folders(parts: list[str], details: _Details) -> str:
    """Look for the title in the parent folder, then the grandparent, then above ("Show/S04/OVA/")."""
    number = ""  # "Show/1/" is the season's number, unless it is all there is or the file says another ("86/")
    generic = None  # the title when no folder above names the show
    folders = parts[:-1]
    # "/home/me/": a user's home folder is no title, nor is anything above it
    for i, parent in enumerate(folders[:-1]):
        if parent.strip().lower() in {"home", "users"}:
            folders = folders[i + 2 :]
            break
    for folder in reversed(folders[-3:]):
        if re.fullmatch(r"\d|0\d", folder.strip()) and details.season in {None, int(folder)}:
            number = number or folder.strip()
            continue
        release = _parse_folder(folder)
        log.info("Folder guess: %s -> %s", folder, release)

        if _GENERIC_FOLDER.fullmatch(folder.strip()):
            generic = generic or release
            continue
        inside = details.season or 1
        details.fill_from(release)
        if release.title:
            details.spelled = _spelled(folder) if inside == 1 else ""
            if number and details.season is None:
                details.season = int(number)
            return release.title
    if generic:
        details.fill_from(generic)
        return generic.title or number
    return number


def _skip_reason(release: Release, parent: Release | None, parts: list[str]) -> str | None:
    """Why the file isn't an episode, from its name or from a parent folder like "Extras" or "Season 00"."""
    if release.skip or parent is None:
        return release.skip
    if parent.skip:
        return parent.skip
    # "SPs/[Group] Show [Mini Anime 01]": beside the numbered specials, a file with no number or format is a bonus
    if parts[-2].strip().lower() == "sps" and release.episode is None and not release.media_format:
        return "an extra, not an episode"
    if len(parts) > 2 and is_extra_folder(parts[-3]):  # "Extras/Eyecatches/"
        return "an extra, not an episode"
    if parent.season == 0 and not parent.title and not (release.media_format or parent.media_format):
        return "a season 0 special"
    return None


def _words(text: str) -> str | None:
    return " ".join(re.split(r"[^\w']+", text)).strip(" '") or None


def _alt_title(name: str, release: Release) -> str | None:
    """The other name of the show in the file: a bracketed one, or the title after "Movie 01 -"."""
    if match := _MOVIE_SUBTITLE.search(prepare(name)):
        alt = match["subtitle"]
    else:
        alt = next((a for a in release.alt_titles if re.search(r"[^\W\d_]{3}", a)), "")
    return _words(alt)


def _spelled(name: str) -> str:
    name = name if " " in name else re.sub(r"\.(?!\w{2,4}$)|_", " ", name)
    match = _SPELLED_TITLE.fullmatch(name)
    return match["title"].strip() if match else ""


def _folder_title(parent: Release | None, release: Release) -> str | None:
    """The parent folder's title when it goes on from the file's own ("Initial D Fifth Stage/Initial D - S05E07")."""
    if not (parent and parent.title and release.title):
        return None
    if not re.search(r"[A-Za-z]", release.title) and re.search(r"[A-Za-z]", parent.title):
        return parent.title  # "Yoru wa Neko/夜夜猫歌 - 01": the folder has the romanised name
    # "09 - Initial D Fifth Stage": the index orders folders
    title = re.sub(r"^\d{1,2}\s+(?=[^\W\d])", "", parent.title)
    return title if title.casefold().startswith(f"{release.title.casefold()} ") else None


def _arc(parts: list[str], release: Release) -> str | None:
    """The arc named by the season folder of a file that has its own title."""
    if len(parts) < 2 or not release.title:
        return None
    match = _ARC_FOLDER.fullmatch(parts[-2].strip())
    return _words(match["arc"]) if match else None


def _named_special(release: Release, parent: Release | None) -> Release | None:
    """The special of "Show - S00E01" inside "Show - Subtitle/": the folder names it, and AniList lists it on its own."""
    if release.season != 0 or not release.skip or not (parent and parent.title and release.title) or parent.season:
        return None
    own, folder = fold_title(release.title), fold_title(parent.title)
    if folder == own or not folder.startswith(own) or _PACK_WORDS.search(parent.title):
        return None
    return replace(release, title=parent.title, season=None, media_format="SPECIAL", skip=None)


def _season_folder(parent: Release | None, grandparent: Release | None, release: Release) -> Release | None:
    """The folder whose season and part apply to a file with a title of its own.

    That is the show's folder ("Show S2/") or a bare "Season 2/" inside it. A folder for another show, or for an
    arc the file names itself, says nothing about this file.
    """
    if parent is None or not release.title:
        return None
    show = grandparent or parent
    return parent if fold_title(show.title or "") == fold_title(release.title) else None


def _unused_season_folder(parent: Release | None, grandparent: Release | None, release: Release) -> bool:
    """Whether a season folder of this show was left out because the file names more than the show ("Show - Finale 1")."""
    if parent is None or not release.title:
        return False
    own, folder = fold_title(release.title), fold_title((grandparent or parent).title or "")
    return (parent.season or 0) > 1 and bool(folder) and own.startswith(folder) and own != folder


def parse_path(path: str, *, skip: bool = True) -> FileInfo:
    """Extract title, episode, year and format from a media path.

    Args:
        path (str): Path to the video, or the media title for streams.
        skip (bool): Raise for files that aren't episodes to record, False to parse them anyway.

    Returns:
        FileInfo: What the path says about the media.

    Raises:
        ParseError: If the file isn't an episode to record, or neither the filename nor its folders have a title.
    """
    parts = _split_path(path)
    name = parts[-1]
    release = parse_release(name)
    log.info("File name guess: %s -> %s", name, release)
    parent = _parse_folder(parts[-2]) if len(parts) > 1 else None
    release = _named_special(release, parent) or release
    if skip and (reason := _skip_reason(release, parent, parts)):
        raise ParseError(f"'{name}' is {reason}. Not updating.")

    grandparent = None
    details = _Details(release.season, release.part, release.year, release.media_format)
    if parent and not parent.title:  # "OVA/", "Specials/"
        details.media_format = details.media_format or parent.media_format
        if release.title and len(parts) > 2:
            grandparent = _parse_folder(parts[-3])
    if folder := _season_folder(parent, grandparent, release):
        details.fill_from(folder)
    # An episode or season first ("E12 - Welcome") means the filename has no title of its own
    title = release.title or _title_from_folders(parts, details)
    if not title and release.episode_title:
        log.info("No folder has a title; using the text after the episode: %s", release.episode_title)
        title = release.episode_title
    if not title:
        raise ParseError(f"Couldn't find title in filename '{name}'! Guess result: {release}")

    episode = 1 if release.episode is None else release.episode
    # A season taken from a folder may not fit the episode ("Show S3/Show - 38" is absolute)
    inherited = (details.season, details.part) != (release.season, release.part)
    info = FileInfo(
        title,
        episode,
        details.season,
        details.part,
        details.year,
        details.media_format,
        folder_season=inherited,
        absolute=release.absolute,
        alt_title=_alt_title(name, release),
        folder_title=_folder_title(parent, release),
        marks=release.marks,
        arc=_arc(parts, release),
        unused_season=_unused_season_folder(parent, grandparent, release),
        untitled=not release.title,
        unnumbered=release.episode is None,
        spelled=_spelled(name) if release.title else details.spelled,
    )
    log.info(
        "Guessed: %s - E%s %s", " ".join(filter(None, (info.query, info.media_format))), episode, info.year or ""
    )
    return info


if __name__ == "__main__":
    # Try names from a terminal and watch the parser work: python3 -m anilist_updater.parsing "name.mkv" ...
    import sys

    logging.basicConfig(stream=sys.stdout, level=logging.DEBUG, format="%(message)s")
    for argument in sys.argv[1:]:
        try:
            print(f"=> {parse_path(argument)}\n")
        except ParseError as error:
            print(f"=> skipped: {error}\n")
