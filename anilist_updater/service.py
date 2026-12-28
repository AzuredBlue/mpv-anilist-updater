"""The three actions mpv can ask for: detect the anime, record an episode, correct a detection."""

import logging
from dataclasses import dataclass, replace
from pathlib import Path

from .api import AniListClient
from .cache import Cache, Pending
from .errors import AniListError, SkipUpdate
from .models import AnimeInfo, Correction, Options, Outcome, Status
from .parsing import parse_path
from .resolve import refresh, resolve
from .rules import Save, plan_update

log = logging.getLogger(__name__)

# A missing or expired token is the user's to fix; the queue waits for it.
AUTH_ERRORS = {401}


@dataclass(frozen=True, slots=True)
class Drained:
    """What a drain did: updates sent, updates given up on, and the error that made it stop, if any."""

    sent: int = 0
    dropped: int = 0
    waiting: AniListError | None = None

    def __add__(self, other: "Drained") -> "Drained":
        """Both drains' counts; it is waiting if the later one is."""
        return Drained(self.sent + other.sent, self.dropped + other.dropped, other.waiting)

    def suffix(self) -> str:
        """The note for an action's message, empty when nothing happened."""
        parts = [f"{self.sent} synced"] * bool(self.sent) + [f"{self.dropped} dropped"] * bool(self.dropped)
        return f" · Queue: {', '.join(parts)}" if parts else ""


def _update_message(before: AnimeInfo, after: AnimeInfo, saves: list[Save]) -> str:
    name = before.anime_name or before.guessed_name
    progress = (
        f"{after.current_progress}/{after.total_episodes}"
        if after.total_episodes
        else f"Episode {after.current_progress}"
    )
    parts = ["AniList", name, progress]
    if before.current_progress is None and before.current_status is None:
        parts.append("Added")
        if after.current_status == Status.COMPLETED:
            parts.append(Status.COMPLETED.label)
    elif after.current_status and (len(saves) > 1 or after.current_status != before.current_status):
        parts.append(after.current_status.label)
    return " · ".join(parts)


def _label(path: str, info: AnimeInfo | None) -> str:
    return f"{info.anime_name or info.guessed_name} · Episode {info.episode}" if info else Path(path).name


class Service:
    """Actions over an AniList client, a cache and the user's options."""

    def __init__(self, options: Options, client: AniListClient, cache: Cache, pending: Pending) -> None:
        """Bind the collaborators."""
        self.options = options
        self.client = client
        self.cache = cache
        self.pending = pending

    def _apply(
        self, path: str, info: AnimeInfo, seen: dict[int, AnimeInfo]
    ) -> tuple[AnimeInfo, list[Save], AnimeInfo]:
        """Save the info's episode; `seen` holds the entries already read this run, to not read them again.

        Returns:
            tuple[AnimeInfo, list[Save], AnimeInfo]: The entry before, the saves made and the entry after.
        """
        self.client.require_token()
        if known := seen.get(info.anime_id):
            info = replace(
                info,
                anime_name=known.anime_name,
                current_progress=known.current_progress,
                current_status=known.current_status,
                total_episodes=known.total_episodes,
                mal_id=known.mal_id,
                cover=known.cover,
            )
        else:
            info = refresh(self.client, info)
        saves = plan_update(info, self.options)
        for save in saves:
            saved = self.client.save_entry(info.anime_id, save.status, save.progress)

        updated = replace(info, current_progress=saved["progress"], current_status=Status(saved["status"]))
        seen[info.anime_id] = updated
        self.cache.put(path, updated)
        return info, saves, updated

    def _mapped(self, path: str, info: AnimeInfo) -> AnimeInfo:
        """An earlier detection as the user's correction since then maps it, if they made one."""
        entry = self.cache.get(path, info.guessed_name)
        return (entry and entry.corrected and entry.info_for(info.absolute_episode)) or info

    def _send(self, path: str, queued: AnimeInfo | None, seen: dict[int, AnimeInfo]) -> str | AniListError:
        """Try one queued update: "sent", "dropped" (can't be done, ever), "failed" (kept) or why to wait."""
        try:
            info = self._mapped(path, queued) if queued else self._detect(path, seen)
            info, _, updated = self._apply(path, info, seen)
        except SkipUpdate as e:
            log.info("Dropped queued update (%s): %s", _label(path, queued), e)
            return "dropped"
        except AniListError as e:
            if e.retryable or e.status in AUTH_ERRORS:
                log.info("Queued updates wait, AniList says: %s", e)
                return e
            log.warning("Dropped queued update (%s): %s", _label(path, queued), e)
            return "dropped"
        except Exception:
            log.warning("Couldn't send queued update (%s); keeping it", _label(path, queued), exc_info=True)
            return "failed"
        log.info('Sent queued update: "%s" to %s', info.anime_name, updated.current_progress)
        return "sent"

    def drain(self, seen: dict[int, AnimeInfo] | None = None, anime_id: int | None = None) -> Drained:
        """Send the queued updates, oldest first. Only called once a request has just worked.

        Each one leaves the queue only after it is saved, so a run killed in between sends it again; the
        second time the episode is no longer new and is dropped. Failures never escape: the action it runs in
        goes on, an update that failed unexpectedly stays queued, and AniList failing again stops the rest.

        Args:
            seen (dict[int, AnimeInfo] | None): Entries already read this run, to not read them again.
            anime_id (int | None): Send only the updates of this anime, and those not detected yet.

        Returns:
            Drained: How many updates were sent and dropped, and whether AniList made it stop.
        """

        def wanted() -> list[tuple[str, AnimeInfo | None]]:
            items = self.pending.items()
            return [(path, info) for path, info in items if not info or anime_id in {None, info.anime_id}]

        if not wanted():
            return Drained()
        sent = dropped = 0
        seen = {} if seen is None else seen
        waiting = None
        with self.pending.sending() as alone:
            if not alone:
                return Drained(waiting=AniListError("Another mpv is sending the queue.", retryable=True))
            for path, queued in wanted():
                result = self._send(path, queued, seen)
                if isinstance(result, AniListError):
                    waiting = result
                    break
                sent += result == "sent"
                dropped += result == "dropped"
                if result != "failed":
                    self.pending.remove(path, queued)
        self.cache.save()
        return Drained(sent, dropped, waiting)

    def _queue(self, path: str, info: AnimeInfo | None, reason: AniListError) -> Outcome:
        try:
            self.pending.add(path, info)
        except OSError as e:
            raise AniListError(f"{_label(path, info)} · Not saved or queued · {reason} · {e}") from e
        message = f"{_label(path, info)} · Queued · {reason}"
        if reason.status in AUTH_ERRORS:  # for the user to fix, so shown as an error
            raise AniListError(message, reason.status) from reason
        return Outcome(info, message, warning=True)

    def info(self, path: str) -> Outcome:
        """Detect the anime and episode for a file and, if AniList had to be asked, send the queue."""
        seen = {}
        info = self._detect(path, seen)
        if seen:  # it is reachable
            self.drain(seen)
        return Outcome(info)

    def _detect(self, path: str, seen: dict[int, AnimeInfo]) -> AnimeInfo:
        """Find the anime and episode for a file, from the cache when it knows the directory.

        An entry that had to be read from AniList is added to `seen`.

        Raises:
            AniListError: If the anime has to be looked up and AniList can't answer.
        """
        file = parse_path(path)
        entry = self.cache.get(path, file.query, file.episode)
        cached = entry.info_for(file.episode) if entry else None
        if cached:
            log.info('Using cached data for "%s": %s', file.query, cached.anime_id)

        info = cached or resolve(self.client, file)

        # An unfinished season has no episode count at first; corrected and sliding entries fill it in later.
        # Entries cached by earlier versions have no cover.
        stale = cached and (
            ((entry.corrected or self.cache.sliding) and info.total_episodes is None) or info.cover is None
        )
        if stale:
            try:
                info = refresh(self.client, info)
            except AniListError as e:
                if not e.retryable:
                    raise
                log.info("Keeping the cached data, couldn't refresh it: %s", e)
                stale = False

        # A cache hit isn't stored again, or its TTL would never run out.
        if (not cached or stale) and info.current_progress is not None:
            self.cache.put(path, info)
        self.cache.save()
        if not cached or stale:
            seen.setdefault(info.anime_id, info)
        return info

    def update(self, path: str, info: AnimeInfo | None) -> Outcome:
        """Record the info's episode on AniList according to the user's options, detecting it if there is none.

        If AniList can't be reached, or has no valid token, the update is queued instead. Queued episodes of the
        same anime go first, so they don't land behind this one; the other queued ones are sent once it has
        worked, or been skipped after AniList answered.

        Raises:
            AniListError: If AniList refuses the update, for a reason waiting won't fix, or the token is at fault.
            SkipUpdate: If the episode shouldn't be recorded.
        """
        seen, first = {}, Drained()
        try:
            info = self._mapped(path, info) if info else self._detect(path, seen)
            first = self.drain(seen, info.anime_id)
            if first.waiting:
                raise first.waiting
            before, saves, updated = self._apply(path, info, seen)
        except AniListError as e:
            if not (e.retryable or e.status in AUTH_ERRORS):
                raise
            return self._queue(path, info, e)
        except SkipUpdate:
            self.drain(seen)
            raise
        finally:
            self.cache.save()
        drained = first + self.drain(seen)
        return Outcome(
            updated, _update_message(before, updated, saves) + drained.suffix(), warning=bool(drained.dropped)
        )

    def correct(self, path: str, info: AnimeInfo | None, correction: Correction) -> Outcome:
        """Apply the user's fixes to a detection: the AniList entry, the episode mapping and the status.

        Raises:
            SkipUpdate: If the correction changes nothing.
        """
        if info is None:
            file = parse_path(path, skip=False)
            info = AnimeInfo(episode=file.episode, guessed_name=file.query, absolute_episode=file.episode)

        changes = []
        id_changed = info.anime_id != correction.anime_id
        if id_changed:
            changes.append(f"#{correction.anime_id}")
            info = refresh(self.client, info, correction.anime_id)

        current_episode = info.episode or info.absolute_episode
        episode = max(1, correction.episode or current_episode)
        if (correction.episode or id_changed) and info.total_episodes and episode > info.total_episodes:
            raise SkipUpdate(f"Episode {episode} out of range (1-{info.total_episodes}).")
        episode_changed = episode != current_episode
        if episode_changed:
            changes.append(f"Episode {episode}")

        status = correction.status if correction.status != info.current_status else None
        score = correction.score
        if status or score is not None:
            if status:
                changes.append(status.label)
            if score is not None:
                changes.append(f"Score {score:g}" if score else "Score cleared")
            if id_changed or episode_changed:  # kept even if AniList refuses what follows
                self.cache.put(path, replace(info, episode=episode), corrected=True)
                self.cache.save()
            self.client.save_entry(correction.anime_id, status, score=score)
            info = replace(info, current_status=status or info.current_status)

        if not changes:
            raise SkipUpdate("No changes.")

        info = replace(info, episode=episode)
        self.cache.put(path, info, corrected=id_changed or episode_changed)
        temporary = not self.cache.save() and (id_changed or episode_changed)
        heading = "Temporary mapping (cache write failed)" if temporary else "Saved"
        self.drain()
        return Outcome(
            info, " · ".join([heading, info.anime_name or info.guessed_name, *changes]), warning=temporary
        )
