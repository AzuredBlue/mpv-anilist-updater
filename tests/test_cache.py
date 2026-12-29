import json
import os
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from anilist_updater import cache as cache_module
from anilist_updater.cache import CORRECTED_TTL, LOCK_STALE, Cache, Pending, _key, _legacy_key, _title_key
from anilist_updater.models import AnimeInfo, Options, Status

PATH = "/anime/Show/Show - 13.mkv"
INFO = AnimeInfo(
    anime_id=7,
    anime_name="Show 2",
    episode=1,
    current_progress=0,
    total_episodes=12,
    current_status=Status.CURRENT,
    guessed_name="Show",
    absolute_episode=13,
)


class Clock:
    now = 1_000_000.0

    def __call__(self):
        return self.now


def make(tmp_path, clock=None, **options):
    return Cache(Options(**options), tmp_path / "cache.json", clock or Clock())


def test_round_trip_and_episode_mapping(tmp_path):
    cache = make(tmp_path)
    cache.put(PATH, INFO)
    cache.save()

    entry = make(tmp_path).get(PATH, "Show")
    assert entry.offset == 12
    assert entry.info_for(14).episode == 2
    assert entry.info_for(12) is None
    assert entry.info_for(26) is None


def test_mal_id_and_cover_survive_the_cache(tmp_path):
    cache = make(tmp_path)
    cache.put(PATH, replace(INFO, mal_id=4242, cover="cover.jpg"))
    cache.save()
    info = make(tmp_path).get(PATH, "Show").info_for(14)
    assert (info.mal_id, info.cover) == (4242, "cover.jpg")


def test_other_title_or_directory_misses(tmp_path):
    cache = make(tmp_path)
    cache.put(PATH, INFO)
    assert cache.get(PATH, "Other") is None
    assert cache.get("/elsewhere/file.mkv", "Show") is None


def test_title_punctuation_does_not_miss(tmp_path):
    cache = make(tmp_path)
    cache.put(PATH, replace(INFO, guessed_name="Show-Name! 3"))
    assert cache.get(PATH, "Show Name 3") is not None


def test_normal_entry_expires(tmp_path):
    clock = Clock()
    cache = make(tmp_path, clock, cache_refresh_rate=1)
    cache.put(PATH, INFO)
    cache.save()
    clock.now += 3601
    assert make(tmp_path, clock, cache_refresh_rate=1).get(PATH, "Show") is None


def test_normal_entry_does_not_slide(tmp_path):
    clock = Clock()
    cache = make(tmp_path, clock, cache_refresh_rate=10)
    cache.put(PATH, INFO)
    ttl = cache.get(PATH, "Show").ttl
    clock.now += 30_000
    assert cache.get(PATH, "Show").ttl == ttl


def test_sliding_extends_only_past_half_of_the_window(tmp_path):
    clock = Clock()
    cache = make(tmp_path, clock, cache_refresh_rate=10, cache_mode="sliding")
    cache.put(PATH, INFO)
    ttl = cache.get(PATH, "Show").ttl
    clock.now += 10_000
    assert cache.get(PATH, "Show").ttl == ttl
    clock.now += 10_000
    assert cache.get(PATH, "Show").ttl == clock.now + 36_000


def test_corrected_entries_last_longer_and_stay_corrected(tmp_path):
    clock = Clock()
    cache = make(tmp_path, clock)
    cache.put(PATH, INFO, corrected=True)
    cache.put(PATH, INFO)
    entry = cache.get(PATH, "Show")
    assert entry.corrected
    assert entry.ttl == clock.now + CORRECTED_TTL


def test_a_detection_past_a_correction_goes_beside_it(tmp_path):
    cache = make(tmp_path)
    cache.put(PATH, INFO, corrected=True)
    cache.put("/anime/Show/Show - 25.mkv", replace(INFO, anime_id=8, absolute_episode=25))
    cache.save()

    reread = make(tmp_path)
    corrected, detected = reread.get(PATH, "Show", 13), reread.get(PATH, "Show", 26)
    assert (corrected.anime_id, corrected.corrected, corrected.info_for(13).episode) == (7, True, 1)
    assert (detected.anime_id, detected.corrected, detected.info_for(26).episode) == (8, False, 2)


def test_dropping_an_expired_entry_keeps_one_renewed_meanwhile(tmp_path):
    clock = Clock()
    old = make(tmp_path, clock)
    old.put(PATH, INFO)
    old.save()
    clock.now += 25 * 3600
    other, correcting = make(tmp_path, clock), make(tmp_path, clock)
    assert other.get("/b/x.mkv", "Other") is None
    correcting.put(PATH, replace(INFO, anime_id=8), corrected=True)
    correcting.save()
    other.save()
    assert make(tmp_path, clock).get(PATH, "Show").anime_id == 8


def test_a_correction_made_while_another_run_detects_is_kept(tmp_path):
    detecting, correcting = make(tmp_path), make(tmp_path)
    assert detecting.get(PATH, "Show") is None
    correcting.put(PATH, replace(INFO, anime_id=8), corrected=True)
    correcting.save()
    detecting.put(PATH, INFO)
    detecting.save()
    assert make(tmp_path).get(PATH, "Show").anime_id == 8


def test_shows_in_one_directory_keep_their_own_entries(tmp_path):
    cache = make(tmp_path)
    cache.put(PATH, INFO, corrected=True)
    cache.put("/anime/Show/Other - 05.mkv", replace(INFO, anime_id=8, guessed_name="Other"))
    cache.save()

    reread = make(tmp_path)
    assert (reread.get(PATH, "Show").anime_id, reread.get(PATH, "Show").corrected) == (7, True)
    assert reread.get(PATH, "Other").anime_id == 8


def test_saving_keeps_entries_written_by_a_parallel_run(tmp_path):
    clock = Clock()
    first, second = make(tmp_path, clock), make(tmp_path, clock)
    first.get(PATH, "Show"), second.get(PATH, "Show")
    first.put("/a/one.mkv", INFO)
    second.put("/b/two.mkv", INFO)
    first.save()
    second.save()
    assert set(json.loads((tmp_path / "cache.json").read_text())) == {_key("/a/x", "Show"), _key("/b/x", "Show")}


def test_legacy_entry_is_migrated(tmp_path):
    legacy = {
        _legacy_key(PATH): {
            "guessed_name": "Show",
            "anime_name": "Show 2",
            "anime_id": 7,
            "mal_id": 4242,
            "current_progress": 3,
            "relative_progress": "19->7",
            "total_episodes": 12,
            "current_status": "CURRENT",
            "corrected": True,
            "ttl": Clock.now + 100,
        },
        "broken": {"guessed_name": "x"},
    }
    (tmp_path / "cache.json").write_text(json.dumps(legacy), encoding="utf-8")

    cache = make(tmp_path)
    assert cache.get(PATH, "Show").info_for(20).episode == 8
    assert cache.get(PATH, "Show").info_for(20).mal_id == 4242
    cache.save()

    saved = json.loads((tmp_path / "cache.json").read_text(encoding="utf-8"))
    assert list(saved) == [_key(PATH, "Show")]
    assert saved[_key(PATH, "Show")]["offset"] == 12
    assert "relative_progress" not in saved[_key(PATH, "Show")]


def test_unchanged_cache_is_not_rewritten(tmp_path):
    cache = make(tmp_path)
    cache.get(PATH, "Show")
    cache.save()
    assert not (tmp_path / "cache.json").exists()


def test_corrupt_file_starts_empty(tmp_path):
    (tmp_path / "cache.json").write_text("{nope", encoding="utf-8")
    assert make(tmp_path).get(PATH, "Show") is None


def test_streams_without_a_directory_get_one_entry_per_title(tmp_path):
    cache = make(tmp_path)
    cache.put("A Episode 5", replace(INFO, guessed_name="A"), corrected=True)
    cache.put("B Episode 3", replace(INFO, anime_id=8, guessed_name="B"))
    cache.save()

    entry = make(tmp_path).get("A Episode 6", "A")
    assert entry is not None
    assert entry.corrected


def test_queue_change_waits_for_a_held_lock_then_goes_ahead(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_module, "LOCK_WAIT", 0.1)
    lock = tmp_path / "queue.lock"
    lock.touch()
    start = time.monotonic()
    Pending(tmp_path / "queue.json").add(PATH, replace(INFO, anime_id=3))
    assert time.monotonic() - start >= 0.1
    assert json.loads((tmp_path / "queue.json").read_text(encoding="utf-8"))[0]["info"]["anime_id"] == 3
    assert lock.exists()  # not ours to remove


def test_queue_change_takes_over_a_lock_left_by_a_killed_run(tmp_path):
    lock = tmp_path / "queue.lock"
    lock.touch()
    old = lock.stat().st_mtime - LOCK_STALE - 1
    os.utime(lock, (old, old))
    Pending(tmp_path / "queue.json").add(PATH, replace(INFO, anime_id=3))
    assert (tmp_path / "queue.json").exists()
    assert not lock.exists()


def test_a_stale_lock_taken_over_by_another_run_first_is_left_to_it(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_module, "LOCK_WAIT", 0.1)
    lock = tmp_path / "queue.lock"
    lock.touch()
    os.utime(lock, (1, 1))

    stat = Path.stat

    def then_the_other_run(self, **kwargs):
        seen = stat(self, **kwargs)
        if self == lock:
            os.utime(lock)  # as new as the other run's own
        return seen

    monkeypatch.setattr(Path, "stat", then_the_other_run)
    Pending(tmp_path / "queue.json").add(PATH, replace(INFO, anime_id=3))
    assert lock.exists()


def test_queue_change_releases_its_lock(tmp_path):
    queue = Pending(tmp_path / "queue.json")
    queue.add(PATH, replace(INFO, anime_id=3))
    queue.remove(PATH, replace(INFO, anime_id=3))
    assert not (tmp_path / "queue.lock").exists()
    assert not (tmp_path / "queue.json").exists()


def test_a_damaged_file_is_kept_aside_when_it_is_replaced(tmp_path):
    """A typo made while editing cache.json by hand must not cost every correction in it."""
    (tmp_path / "cache.json").write_text('{"corrections": ', encoding="utf-8")
    (tmp_path / "queue.json").write_text('["updates" ', encoding="utf-8")
    cache = make(tmp_path)
    cache.put(PATH, INFO)
    cache.save()
    Pending(tmp_path / "queue.json").add(PATH, INFO)
    assert make(tmp_path).get(PATH, "Show") is not None
    assert (tmp_path / "cache.json.bad").read_text(encoding="utf-8") == '{"corrections": '
    assert (tmp_path / "queue.json.bad").read_text(encoding="utf-8") == '["updates" '


def test_a_byte_order_mark_is_no_damage(tmp_path):
    cache, queue = make(tmp_path), Pending(tmp_path / "queue.json")
    cache.put(PATH, INFO)
    cache.save()
    queue.add(PATH, INFO)
    for file in (tmp_path / "cache.json", tmp_path / "queue.json"):
        file.write_text(file.read_text(encoding="utf-8"), encoding="utf-8-sig")
    assert make(tmp_path).get(PATH, "Show") is not None
    assert len(queue.items()) == 1


def unreadable(monkeypatch, name):
    read = Path.read_text

    def refuse(self, *args, **kwargs):
        if self.name == name:
            raise PermissionError(13, "in use by another process", str(self))
        return read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", refuse)


def test_a_cache_that_cannot_be_read_is_not_overwritten(tmp_path, monkeypatch):
    cache = make(tmp_path)
    cache.put(PATH, INFO, corrected=True)
    cache.save()
    with monkeypatch.context() as patch:
        unreadable(patch, "cache.json")
        other = make(tmp_path)
        assert other.get(PATH, "Show") is None
        other.put("/b/Other - 01.mkv", replace(INFO, guessed_name="Other"))
        other.save()
    assert make(tmp_path).get(PATH, "Show").corrected


def test_a_queue_that_cannot_be_read_is_not_overwritten(tmp_path, monkeypatch):
    queue = Pending(tmp_path / "queue.json")
    queue.add(PATH, INFO)
    with monkeypatch.context() as patch:
        unreadable(patch, "queue.json")
        assert queue.items() == []
        with pytest.raises(PermissionError):
            queue.add(PATH, replace(INFO, episode=2))
        queue.remove(PATH, INFO)
    assert queue.items() == [(PATH, INFO)]


@pytest.mark.parametrize("bad", [None, "x", []])
@pytest.mark.parametrize("field", ["ttl", "offset", "total_episodes", "anime_id"])
def test_an_entry_with_a_wrong_value_does_not_break_the_others(tmp_path, field, bad):
    cache = make(tmp_path)
    cache.put(PATH, INFO)
    cache.put("/b/Other - 01.mkv", replace(INFO, guessed_name="Other"))
    cache.save()
    file = tmp_path / "cache.json"
    saved = json.loads(file.read_text(encoding="utf-8"))
    saved[_key(PATH, "Show")][field] = bad
    file.write_text(json.dumps(saved), encoding="utf-8")

    if entry := make(tmp_path).get(PATH, "Show"):
        entry.info_for(13)
    assert make(tmp_path).get("/b/Other - 01.mkv", "Other").info_for(13).episode == 1


def test_numbers_typed_as_text_are_read(tmp_path):
    cache = make(tmp_path)
    cache.put(PATH, INFO, corrected=True)
    cache.save()
    file = tmp_path / "cache.json"
    saved = json.loads(file.read_text(encoding="utf-8"))
    saved[_key(PATH, "Show")] |= {"anime_id": "8", "offset": "11"}
    file.write_text(json.dumps(saved), encoding="utf-8")
    info = make(tmp_path).get(PATH, "Show").info_for(13)
    assert (info.anime_id, info.episode) == (8, 2)


@pytest.mark.parametrize("other", ["Show - OVA 01.mkv", "Show (2024) - 01.mkv", "Show!! - 01.mkv"])
def test_another_anime_with_the_same_title_gets_its_own_entry(tmp_path, other):
    cache = make(tmp_path)
    cache.put(PATH, INFO, corrected=True)
    other = f"/anime/Show/{other}"
    assert cache.get(other, "Show") is None
    cache.put(other, replace(INFO, anime_id=8))
    assert (cache.get(PATH, "Show").anime_id, cache.get(other, "Show").anime_id) == (7, 8)


@pytest.mark.parametrize("corrected", [True, False])
def test_a_correction_shared_by_those_is_kept_for_each_of_them(tmp_path, corrected):
    first = make(tmp_path)
    first.put(PATH, INFO, corrected=corrected)
    first.save()
    file = tmp_path / "cache.json"
    entry = json.loads(file.read_text(encoding="utf-8"))[_key(PATH, "Show")]
    file.write_text(json.dumps({_title_key(PATH, "Show"): entry}), encoding="utf-8")

    for path in (PATH, "/anime/Show/Show - OVA 01.mkv"):
        cache = make(tmp_path)
        assert bool(cache.get(path, "Show")) == corrected
        cache.save()


def test_a_long_series_without_an_episode_count_has_no_last_episode(tmp_path):
    cache = make(tmp_path)
    cache.put(PATH, replace(INFO, total_episodes=None, absolute_episode=1))
    assert cache.get(PATH, "Show").info_for(1100).episode == 1100


@pytest.mark.parametrize("corrected", [True, False])
def test_an_extended_expiry_is_saved(tmp_path, corrected):
    clock = Clock()
    cache = make(tmp_path, clock, cache_mode="sliding")
    cache.put(PATH, INFO, corrected=corrected)
    cache.save()
    window = CORRECTED_TTL if corrected else 24 * 3600
    for _ in range(2):
        clock.now += window * 0.75
        cache = make(tmp_path, clock, cache_mode="sliding")
        assert cache.get(PATH, "Show") is not None
        cache.save()


def test_extending_a_correction_does_not_undo_a_newer_one(tmp_path):
    clock = Clock()
    first = make(tmp_path, clock)
    first.put(PATH, INFO, corrected=True)
    first.save()
    clock.now += CORRECTED_TTL * 0.75
    watching, correcting = make(tmp_path, clock), make(tmp_path, clock)
    watching.get(PATH, "Show")
    correcting.put(PATH, replace(INFO, anime_id=8), corrected=True)
    correcting.save()
    watching.save()
    assert make(tmp_path, clock).get(PATH, "Show").anime_id == 8


def test_a_failed_write_leaves_no_temporary_file(tmp_path, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(json, "dump", refuse)
    cache = make(tmp_path)
    cache.put(PATH, INFO)
    assert not cache.save()
    assert list(tmp_path.iterdir()) == []


def test_sending_lock_is_released_when_a_player_exits(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_module, "LOCK_WAIT", 0.1)
    queue = tmp_path / "queue.json"
    script = """
import os
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
import sys
from pathlib import Path
from anilist_updater.cache import Pending

with Pending(Path(sys.argv[1])).sending() as held:
    os._exit(0 if held else 1)
"""
    subprocess.run([sys.executable, "-c", script, str(queue)], check=True)  # ruff: ignore[subprocess-without-shell-equals-true]
    with Pending(queue).sending() as held:
        assert held
