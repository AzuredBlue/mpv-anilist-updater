"""Per-directory cache of detected anime, so most files load without searching AniList."""

import json
import logging
import os
import time
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict, dataclass, replace
from functools import cached_property
from pathlib import Path
from typing import Any, Self, TypeVar

from .models import AnimeInfo, Options, Status
from .release import fold_title, parse_release

if os.name == "nt":
    import msvcrt
else:
    import fcntl

log = logging.getLogger(__name__)
T = TypeVar("T")

CACHE_PATH = Path(__file__).resolve().parent.parent / "cache.json"
QUEUE_PATH = Path(__file__).resolve().parent.parent / "queue.json"
CORRECTED_TTL = 28 * 24 * 60 * 60
LOCK_WAIT = 2
LOCK_STALE = 120


def _write_json(path: Path, payload: object) -> None:
    """Replace `path` with `payload` in one step, so an interrupted run can't leave half a file.

    Raises:
        PermissionError: If another process keeps `path` open through all the retries.
    """
    import tempfile  # ruff: ignore[import-outside-top-level]

    tmp = tempfile.NamedTemporaryFile(  # ruff: ignore[open-file-with-context-handler]
        "w", dir=path.parent, suffix=".tmp", delete=False, encoding="utf-8"
    )
    try:  # ruff: ignore[too-many-statements-in-try-clause]
        with tmp:
            json.dump(payload, tmp, ensure_ascii=False, indent=2)
        for attempt in range(5):
            try:
                Path(tmp.name).replace(path)
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05)
            else:
                break
    except BaseException:
        Path(tmp.name).unlink(missing_ok=True)
        raise


def _read_json(path: Path, kind: type[T], *, replacing: bool = False) -> T:
    """Read `path`, as an empty `kind` when it doesn't exist or is damaged.

    A damaged file is kept as `<name>.bad` before `replacing` it, so a typo made in it doesn't cost the rest. One
    that can't be read raises, as writing over it would lose what it holds.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return kind()
    except ValueError:
        raw = None
    if isinstance(raw, kind):
        return raw
    if replacing:
        log.warning("%s is damaged, keeping it as %s.bad", path, path.name)
        path.replace(path.with_name(f"{path.name}.bad"))
    return kind()


def _is_stale(lock: Path) -> bool:
    return time.time() - lock.stat().st_mtime > LOCK_STALE


def _remove_stale(lock: Path) -> None:
    # One run at a time, looking again: by now another may have put its own lock there
    with _locked(lock.with_name(f"{lock.name}.lock")) as held:
        if held and _is_stale(lock):
            lock.unlink()


@contextmanager
def _locked(lock: Path) -> Generator[bool, None, None]:
    """Hold the lock file `lock` while a change is read and written, so two runs can't overwrite each other.

    The lock is a file created exclusively, which every OS does atomically. One left behind by a killed run
    is taken over after `LOCK_STALE` seconds; if it can't be had in `LOCK_WAIT` the change goes ahead
    anyway, as losing the update is worse than the small chance of a clash.

    Yields:
        bool: Whether the lock is held.
    """
    deadline, held = time.monotonic() + LOCK_WAIT, False
    while not held and time.monotonic() < deadline:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            held = True
        except FileExistsError:
            try:
                if _is_stale(lock):
                    _remove_stale(lock)
                    continue
            except OSError:
                pass
            time.sleep(0.05)
        except OSError:
            break
    try:
        yield held
    finally:
        if held:
            lock.unlink(missing_ok=True)


def _title_key(filepath: str, title: str) -> str:
    # Streams are named by title alone; in a folder, each title gets its own entry.
    directory = os.path.dirname(filepath)
    return f"{directory}|{fold_title(title)}" if directory else f"title:{title}"


def _key(filepath: str, title: str) -> str:
    # "Show OVA", "Show (2024)" and "Show!!" are read as the title "Show", but aren't the same anime
    file = parse_release(Path(filepath).name)
    return f"{_title_key(filepath, title)}|{file.media_format or ''}|{file.year or ''}|{file.marks}"


def _beside(key: str) -> str:
    """Where a detection goes for episodes outside the user's correction, so as not to replace it."""
    return f"{key}|detected"


def _legacy_key(filepath: str) -> str:
    import hashlib  # ruff: ignore[import-outside-top-level]

    return hashlib.sha256(os.path.dirname(filepath).encode()).hexdigest()


@dataclass(slots=True)
class Entry:
    """The anime a directory resolved to.

    A file's episode relative to the entry is `absolute - offset`: with offset 12, absolute 13 is episode 1.
    """

    guessed_name: str
    anime_id: int
    anime_name: str | None
    current_progress: int | None
    total_episodes: int | None
    current_status: Status | None
    offset: int
    corrected: bool
    ttl: float
    mal_id: int | None = None
    cover: str | None = None

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> Self:
        """Read an entry, converting the old `"19->7"` mapping."""
        offset = raw.get("offset")
        if offset is None:
            absolute, _, relative = raw["relative_progress"].partition("->")
            offset = int(absolute) - int(relative)
        total = raw.get("total_episodes")
        return cls(
            guessed_name=raw["guessed_name"],
            anime_id=int(raw["anime_id"]),
            anime_name=raw.get("anime_name"),
            current_progress=raw.get("current_progress"),
            total_episodes=None if total is None else int(total),
            current_status=Status(raw["current_status"]) if raw.get("current_status") else None,
            offset=int(offset),
            corrected=bool(raw.get("corrected")),
            ttl=float(raw["ttl"]),
            mal_id=raw.get("mal_id"),
            cover=raw.get("cover"),
        )

    def to_json(self) -> dict[str, Any]:
        """Serialise for the cache file."""
        return asdict(self)

    def info_for(self, absolute: int) -> AnimeInfo | None:
        """The cached info for a file's absolute episode, or None if it falls outside the entry."""
        relative = absolute - self.offset
        if relative < 1 or (self.total_episodes and relative > self.total_episodes):
            return None
        return AnimeInfo(
            anime_id=self.anime_id,
            anime_name=self.anime_name or self.guessed_name,
            episode=relative,
            current_progress=self.current_progress,
            total_episodes=self.total_episodes,
            current_status=self.current_status,
            guessed_name=self.guessed_name,
            absolute_episode=absolute,
            mal_id=self.mal_id,
            cover=self.cover,
        )


class Cache:
    """Read lazily, written at most once and only if something changed.

    Saving merges just the changed keys into the file as it is then, so runs in parallel don't undo each other.
    """

    def __init__(self, options: Options, path: Path = CACHE_PATH, clock: Callable[[], float] = time.time) -> None:
        """Create a cache over `path`; `clock` is injectable for tests."""
        self.sliding = options.sliding
        self._ttl = float(options.cache_refresh_rate) * 3600
        self._path = path
        self._clock = clock
        self._changed: set[str] = set()
        self._corrected: set[str] = set()  # those the user corrected in this run
        self._dropped: set[str] = set()
        self._loaded: dict[str, Any] = {}

    @cached_property
    def _entries(self) -> dict[str, Entry]:
        now, entries = self._clock(), {}
        try:
            self._loaded = _read_json(self._path, dict)
        except OSError as e:
            log.warning("Failed reading the cache: %s", e)
        for key, value in self._loaded.items():
            try:
                entry = Entry.from_json(value)
            except (KeyError, ValueError, TypeError, AttributeError):
                self._dropped.add(key)
                continue
            if entry.ttl < now:
                self._dropped.add(key)
            else:
                entries[key] = entry
        return entries

    def _entry(self, filepath: str, title: str) -> Entry | None:
        """The title's entry in the file's directory, moving one stored under an older key to the current one."""
        key = _key(filepath, title)
        if key not in self._entries:
            shared, hashed = _title_key(filepath, title), _legacy_key(filepath)
            # A correction made when "Show" and "Show OVA" shared an entry: there is no telling whose it was
            if (entry := self._entries.get(shared)) and entry.corrected:
                self._entries[key] = replace(entry)
                self._changed.add(key)
            # One entry per directory, stored by the hash of it
            elif (entry := self._entries.get(hashed)) and fold_title(entry.guessed_name) == fold_title(title):
                self._entries[key] = self._entries.pop(hashed)
                self._changed.add(key)
                self._dropped.add(hashed)
        return self._entries.get(key)

    def get(self, filepath: str, guessed_name: str, episode: int | None = None) -> Entry | None:
        """Look up the directory's entry for this title, or the one beside a correction that lacks the episode."""
        key, entry = _key(filepath, guessed_name), self._entry(filepath, guessed_name)
        if entry is None:
            return None
        if episode is not None and not entry.info_for(episode) and _beside(key) in self._entries:
            key = _beside(key)
            entry = self._entries[key]

        if self.sliding or entry.corrected:
            window = CORRECTED_TTL if entry.corrected else self._ttl
            now = self._clock()
            if entry.ttl <= now + window / 2:
                entry.ttl = now + window
                self._changed.add(key)
        return entry

    def put(self, filepath: str, info: AnimeInfo, *, corrected: bool = False) -> None:
        """Store `info` for the file's directory; once corrected, an entry stays corrected and isn't replaced."""
        if info.anime_id is None:
            return
        key, offset = _key(filepath, info.guessed_name), info.absolute_episode - info.episode
        if corrected:
            self._corrected.add(key)
        previous = self._entry(filepath, info.guessed_name)
        if previous and previous.corrected and not corrected:
            corrected = (previous.anime_id, previous.offset) == (info.anime_id, offset)
            key = key if corrected else _beside(key)

        self._entries[key] = Entry(
            guessed_name=info.guessed_name,
            anime_id=info.anime_id,
            anime_name=info.anime_name,
            current_progress=info.current_progress,
            total_episodes=info.total_episodes,
            current_status=info.current_status,
            offset=offset,
            corrected=corrected,
            ttl=self._clock() + (CORRECTED_TTL if corrected else self._ttl),
            mal_id=info.mal_id,
            cover=info.cover,
        )
        self._changed.add(key)

    def save(self) -> bool:
        """Write the cache if it changed, atomically so an interrupted run can't corrupt it; False if it can't be."""
        if not (self._changed or self._dropped):
            return True
        with _locked(self._path.with_suffix(".lock")):
            try:  # ruff: ignore[too-many-statements-in-try-clause]
                stored = _read_json(self._path, dict, replacing=True)
                # Another run may have renewed what this one dropped, or corrected what it detected
                payload = {k: v for k, v in stored.items() if k not in self._dropped or v != self._loaded.get(k)}
                for key in self._changed:
                    known = payload.get(key) or {}
                    unchanged = self._entries[key].corrected and known == self._loaded.get(key)
                    if key in self._corrected or unchanged or not known.get("corrected"):
                        payload[key] = self._entries[key].to_json()
                _write_json(self._path, payload)
                self._loaded = payload
            except OSError as e:
                log.warning("Failed saving cache: %s", e)
                return False
        self._changed.clear()
        self._dropped.clear()
        return True


class Pending:
    """Updates that couldn't reach AniList, kept in `queue.json` until a later run can send them.

    The file exists only while something is pending. Every change re-reads it and is written atomically, so a
    run that is killed leaves the queue as it was before or after that change, never half of it.
    """

    def __init__(self, path: Path = QUEUE_PATH) -> None:
        """Create a queue over `path`."""
        self._path = path

    def _read(self, *, replacing: bool = False) -> list[dict[str, Any]]:
        raw = _read_json(self._path, list, replacing=replacing)
        items = [item for item in raw if isinstance(item, dict) and isinstance(item.get("path"), str)]
        # Older queues lack these fields. Match the defaults used when adding or removing the same item.
        for item in items:
            if isinstance(info := item.get("info"), dict) and info:
                info.setdefault("cover", None)
                info.setdefault("mal_id", None)
        return items

    def _locked(self) -> AbstractContextManager[bool]:
        return _locked(self._path.with_suffix(".lock"))

    @contextmanager
    def sending(self) -> Generator[bool, None, None]:
        """Serialize progress writes. Closing the file releases the lock even when mpv kills the backend.

        Yields:
            bool: Whether this run can send updates.
        """
        # Keep the file so all waiters lock the same inode, including mpv's detached shutdown retry.
        try:
            lock = self._path.with_name("progress.lock").open("a+b")
        except OSError:
            # A read-only installation can still send updates.
            yield True
            return
        with lock:
            lock.seek(0)
            deadline = time.monotonic() + LOCK_WAIT
            while True:
                try:
                    if os.name == "nt":
                        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as e:
                    if not isinstance(e, BlockingIOError) and not (
                        os.name == "nt" and isinstance(e, PermissionError)
                    ):
                        break  # The filesystem may not support locking.
                    if time.monotonic() >= deadline:
                        yield False
                        return
                    time.sleep(0.05)
                else:
                    break
            yield True

    def _write(self, items: list[dict[str, Any]]) -> None:
        if items:
            _write_json(self._path, items)
        else:
            self._path.unlink(missing_ok=True)

    @staticmethod
    def _item(path: str, info: AnimeInfo | None) -> dict[str, Any]:
        return {"path": path, "info": info and info.to_dict()}

    def items(self) -> list[tuple[str, AnimeInfo | None]]:
        """The queued updates, oldest first, without an info if the file wasn't detected; unreadable ones are left out."""
        items = []
        try:
            stored = self._read()
        except OSError as e:
            log.warning("Failed reading the queue: %s", e)
            stored = []
        for raw in stored:
            try:
                info = AnimeInfo.from_dict(raw.get("info"))
            except (ValueError, TypeError, AttributeError):
                continue
            items.append((raw["path"], info))
        return items

    def add(self, path: str, info: AnimeInfo | None) -> None:
        """Queue an update; the same one twice is kept once. A failed write raises, as the update would be lost."""
        item = self._item(path, info)
        with self._locked():
            items = self._read(replacing=True)
            if item not in items:
                self._write([*items, item])

    def remove(self, path: str, info: AnimeInfo | None) -> None:
        """Forget a queued update once it is done; a failed write only means it is tried again."""
        item = self._item(path, info)
        with self._locked():
            try:
                items = self._read()
                if item not in items:
                    return
                items.remove(item)
                self._write(items)
            except OSError as e:
                log.warning("Failed saving the queue: %s", e)
