import errno
import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fakes import FakeClient, media

from anilist_updater import cache as cache_module
from anilist_updater import cli
from anilist_updater.api import AniListClient
from anilist_updater.cache import Cache, Pending
from anilist_updater.errors import AniListError, SkipUpdate
from anilist_updater.models import AnimeInfo, Correction, Options, Status
from anilist_updater.service import Service

PATH = "/anime/[Group] Show - 05 [1080p].mkv"
ENTRY = {"status": "CURRENT", "progress": 4}


class RecordingClient(FakeClient):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.saves, self.scores, self.searches = [], [], 0
        self.statuses = {}

    def search(self, title, year, formats):
        self.searches += 1
        return super().search(title, year, formats)

    def save_entry(self, anime_id, status=None, progress=None, score=None):
        self.saves.append((anime_id, status, progress))
        if score is not None:
            self.scores.append(score)
        status = self.statuses[anime_id] = status or self.statuses.get(anime_id, "CURRENT")
        return {"status": status, "progress": progress}


def make(tmp_path, client, **options):
    opts = Options(**options)
    return Service(opts, client, Cache(opts, tmp_path / "cache.json"), Pending(tmp_path / "queue.json"))


@pytest.fixture
def detected(tmp_path):
    client = RecordingClient(user=[media(1, 12, entry=ENTRY)])
    service = make(tmp_path, client)
    return client, service, service.info(PATH).info


def test_info_then_cache_hit_skips_the_search(tmp_path):
    client = RecordingClient(user=[media(1, 12, entry=ENTRY)])
    first = make(tmp_path, client).info(PATH).info
    assert (first.anime_id, first.episode, first.current_progress) == (1, 5, 4)

    second = make(tmp_path, client).info(PATH).info
    assert client.searches == 1
    assert second == first


def test_info_response_carries_the_mal_id(monkeypatch, tmp_path):
    """Other programs read `info.mal_id` from the response, fresh and from the cache."""
    client = RecordingClient(user=[media(1, 12, mal=4242, entry=ENTRY)])
    monkeypatch.setattr(AniListClient, "from_token_file", lambda: client)
    monkeypatch.setattr(cli, "Cache", lambda options: Cache(options, tmp_path / "cache.json"))
    monkeypatch.setattr(cli, "Pending", lambda: Pending(tmp_path / "queue.json"))
    request = {"action": "info", "path": PATH, "options": {}}

    assert cli.handle(request)["info"]["mal_id"] == 4242
    assert cli.handle(request)["info"]["mal_id"] == 4242
    assert client.searches == 1


def test_info_response_has_a_null_mal_id_when_anilist_has_none(monkeypatch, tmp_path):
    client = RecordingClient(user=[media(1, 12, entry=ENTRY)])
    monkeypatch.setattr(AniListClient, "from_token_file", lambda: client)
    monkeypatch.setattr(cli, "Cache", lambda options: Cache(options, tmp_path / "cache.json"))
    monkeypatch.setattr(cli, "Pending", lambda: Pending(tmp_path / "queue.json"))

    response = cli.handle({"action": "info", "path": PATH, "options": {}})
    assert (response["ok"], response["info"]["mal_id"]) == (True, None)


def test_resolved_info_is_not_refreshed_again(tmp_path):
    client = RecordingClient(user=[media(2, None, entry=ENTRY)])
    service = make(tmp_path, client)
    known = AnimeInfo(
        anime_id=1, episode=1, total_episodes=3, current_progress=0, guessed_name="Show", absolute_episode=1
    )
    service.cache.put(PATH, known, corrected=True)
    assert service.info(PATH).info.anime_id == 2


def test_info_without_list_entry_is_not_cached(tmp_path):
    client = RecordingClient(everything=[media(1, 12)])
    make(tmp_path, client).info(PATH)
    make(tmp_path, client).info(PATH)
    assert client.searches == 2


def test_update_records_progress_and_caches(tmp_path):
    client = RecordingClient(user=[media(1, 12, entry=ENTRY)], by_id={1: media(1, 12, entry=ENTRY)})
    service = make(tmp_path, client)
    outcome = service.update(PATH, service.info(PATH).info)

    assert client.saves == [(1, Status.CURRENT, 5)]
    assert outcome.message == "Show 1 · 5/12"
    assert outcome.info.current_progress == 5
    assert make(tmp_path, client).cache.get(PATH, "Show").current_progress == 5


def test_update_without_episode_total(tmp_path):
    client = RecordingClient(by_id={1: media(1, None, entry=ENTRY)})
    outcome = make(tmp_path, client).update(PATH, replace(episode(5), total_episodes=None))
    assert outcome.message == "Show 1 · Episode 5"


def test_update_skip_reason_propagates(tmp_path):
    client = RecordingClient(by_id={1: media(1, 12, entry={"status": "CURRENT", "progress": 3})})
    info = AnimeInfo(anime_id=1, episode=3, current_progress=3, current_status=Status.CURRENT)
    with pytest.raises(SkipUpdate, match="Already recorded"):
        make(tmp_path, client).update(PATH, info)
    assert client.saves == []


def test_update_adds_missing_entry_when_enabled(tmp_path):
    client = RecordingClient(by_id={1: media(1, 12)})
    info = AnimeInfo(anime_id=1, anime_name="Show 1", episode=1, total_episodes=12)
    outcome = make(tmp_path, client, add_entry_if_missing=True).update(PATH, info)
    assert outcome.message == "Show 1 · 1/12 · Added"


def test_update_uses_the_current_list_state_not_the_cached_one(tmp_path):
    client = RecordingClient(by_id={1: media(1, 12, entry={"status": "COMPLETED", "progress": 12})})
    info = AnimeInfo(anime_id=1, episode=5, current_progress=4, current_status=Status.CURRENT)
    with pytest.raises(SkipUpdate, match="Update skipped · Completed"):
        make(tmp_path, client).update(PATH, info)
    assert client.saves == []


def test_correct_changes_id_episode_and_status(tmp_path):
    client = RecordingClient(user=[media(1, 12, entry=ENTRY)], by_id={2: media(2, 24)})
    service = make(tmp_path, client)
    detected = service.info(PATH).info

    outcome = service.correct(PATH, detected, Correction(2, episode=7, status=Status.PAUSED))
    assert client.saves == [(2, Status.PAUSED, None)]
    assert outcome.message == "Saved · Show 2 · #2 · Episode 7 · Paused"

    entry = make(tmp_path, client).cache.get(PATH, "Show")
    assert (entry.anime_id, entry.corrected, entry.info_for(5).episode) == (2, True, 7)


def test_correct_score_alone_is_one_save_without_a_status(detected):
    client, service, info = detected
    outcome = service.correct(PATH, info, Correction(1, score=8.5))
    assert (client.saves, client.scores) == ([(1, None, None)], [8.5])
    assert outcome.message.endswith("· Score 8.5")
    assert outcome.info.current_status == Status.CURRENT


def test_correct_status_and_score_share_a_save(detected):
    client, service, info = detected
    outcome = service.correct(PATH, info, Correction(1, status=Status.PAUSED, score=7))
    assert (client.saves, client.scores) == ([(1, Status.PAUSED, None)], [7])
    assert outcome.info.current_status == Status.PAUSED


def test_correct_score_zero_clears_it(detected):
    client, service, info = detected
    outcome = service.correct(PATH, info, Correction(1, score=0))
    assert client.scores == [0]
    assert outcome.message.endswith("· Score cleared")


def test_correct_without_changes_is_skipped(detected):
    _, service, info = detected
    with pytest.raises(SkipUpdate, match="No changes"):
        service.correct(PATH, info, Correction(1))


def test_correct_without_detection_parses_the_path(tmp_path):
    client = RecordingClient(by_id={3: media(3, 12)})
    outcome = make(tmp_path, client).correct(PATH, None, Correction(3))
    assert (outcome.info.anime_id, outcome.info.guessed_name, outcome.info.episode) == (3, "Show", 5)


def test_a_correction_survives_watching_past_it(tmp_path):
    """Files numbered 1-24 in one folder, the first 12 corrected: file 13 is another entry."""
    client = RecordingClient(user=[media(1, 24, entry=ENTRY)], by_id={2: media(2, 12, entry=ENTRY)})
    service = make(tmp_path, client)
    service.correct(PATH, service.info(PATH).info, Correction(2))

    later = PATH.replace("05", "13")
    assert make(tmp_path, client).info(later).info.anime_id == 1
    searches = client.searches
    assert make(tmp_path, client).info(PATH).info.anime_id == 2
    assert make(tmp_path, client).info(later).info.anime_id == 1
    assert client.searches == searches


def test_update_does_not_re_add_a_removed_entry(tmp_path):
    client = RecordingClient(by_id={1: media(1, 12)})
    info = AnimeInfo(anime_id=1, episode=5, current_progress=4, current_status=Status.CURRENT, total_episodes=12)
    with pytest.raises(SkipUpdate, match="on your list"):
        make(tmp_path, client).update(PATH, info)
    assert client.saves == []


class Flaky(RecordingClient):
    """A client whose requests fail with `error` while `down`."""

    def __init__(self, error=None, **kwargs):
        super().__init__(**kwargs)
        self.down, self.error, self.requests = False, error or AniListError("maintenance", 503, retryable=True), 0

    def media_by_id(self, anime_id):
        self.requests += 1
        if self.down:
            raise self.error
        return super().media_by_id(anime_id)

    def save_entry(self, anime_id, status=None, progress=None, score=None):
        if self.down:
            raise self.error
        return super().save_entry(anime_id, status, progress, score)


def episode(number, anime_id=1, name="Show"):
    return AnimeInfo(
        anime_id=anime_id,
        anime_name=f"Show {anime_id}",
        episode=number,
        current_progress=number - 1,
        current_status=Status.CURRENT,
        cover=f"{anime_id}.jpg",
        total_episodes=12,
        guessed_name=name,
        absolute_episode=number,
    )


@pytest.fixture
def offline(tmp_path):
    client = Flaky(
        by_id={1: media(1, 12, entry=ENTRY), 2: media(2, 12, entry={"status": "CURRENT", "progress": 1})}
    )
    service = make(tmp_path, client)
    client.down = True
    return client, service, tmp_path / "queue.json"


def test_update_while_anilist_is_down_is_queued(offline):
    client, service, queue = offline
    outcome = service.update(PATH, episode(5))
    assert outcome.warning
    assert "· Queued" in outcome.message
    assert client.saves == []
    assert json.loads(queue.read_text())[0]["info"]["episode"] == 5


def test_update_failure_that_retrying_cannot_fix_is_not_queued(tmp_path):
    client = Flaky(AniListError("bad", 400), by_id={1: media(1, 12, entry=ENTRY)})
    service = make(tmp_path, client)
    client.down = True
    with pytest.raises(AniListError):
        service.update(PATH, episode(5))
    assert not (tmp_path / "queue.json").exists()


def test_detecting_a_new_file_sends_the_queue_once_anilist_answers(offline):
    client, service, queue = offline
    service.update(PATH, episode(5))
    client.down = False
    client.user = [media(2, 12, entry={"status": "CURRENT", "progress": 1})]
    service.info("/other/Show 2 - 02.mkv")
    assert client.saves == [(1, Status.CURRENT, 5)]
    assert not queue.exists()


def test_detecting_a_cached_file_makes_no_request_and_keeps_the_queue(offline):
    client, service, queue = offline
    service.cache.put(PATH, episode(5))
    service.update(PATH, episode(5))
    client.down = False
    before = client.requests
    service.info(PATH)
    assert client.requests == before
    assert queue.exists()


def test_detecting_while_down_fails_without_touching_the_queue(offline):
    client, service, queue = offline
    service.update(PATH, episode(5))
    client.user = [media(2, 12)]
    client.down = False
    client.search = lambda *_: (_ for _ in ()).throw(AniListError("maintenance", 503, retryable=True))
    with pytest.raises(AniListError):
        service.info("/other/Show 2 - 02.mkv")
    assert len(json.loads(queue.read_text())) == 1


def test_still_down_makes_one_request_and_keeps_everything(offline):
    client, service, queue = offline
    service.update(PATH, episode(5))
    service.update(PATH, episode(6))
    before = client.requests
    service.drain()
    assert client.requests == before + 1
    assert [i["info"]["episode"] for i in json.loads(queue.read_text())] == [5, 6]


def test_update_while_still_down_makes_only_its_own_request_and_joins_the_queue(offline):
    client, service, queue = offline
    service.update(PATH, episode(5))
    before = client.requests
    service.update(PATH, episode(6))
    assert client.requests == before + 1
    assert len(json.loads(queue.read_text())) == 2


def test_a_successful_update_sends_the_queue_of_other_anime(offline):
    client, service, queue = offline
    service.update(PATH, episode(5))
    service.update(PATH, episode(6))
    client.down = False
    outcome = service.update("/other/Show 2 - 02.mkv", episode(2, anime_id=2, name="Other"))
    assert client.saves == [(2, Status.CURRENT, 2), (1, Status.CURRENT, 5), (1, Status.CURRENT, 6)]
    assert outcome.message.endswith("· Queue: 2 synced")
    assert not queue.exists()


def test_queued_episodes_of_the_same_anime_are_sent_before_the_current_one(offline):
    client, service, queue = offline
    service.update(PATH, episode(5))
    client.down = False
    outcome = service.update(PATH, episode(7))
    assert client.saves == [(1, Status.CURRENT, 5), (1, Status.CURRENT, 7)]
    assert outcome.message.endswith("· Queue: 1 synced")
    assert not queue.exists()


def test_a_queued_first_episode_of_a_rewatch_is_sent_before_the_second(tmp_path):
    client = Flaky(by_id={1: media(1, 12, entry={"status": "COMPLETED", "progress": 12})})
    service = make(tmp_path, client, set_completed_to_rewatching_on_first_episode=True)
    client.down = True
    service.update(PATH, episode(1))
    client.down = False
    service.update(PATH, episode(2))
    assert client.saves == [(1, Status.REPEATING, 0), (1, None, 1), (1, Status.REPEATING, 2)]
    assert not (tmp_path / "queue.json").exists()


def test_a_skipped_update_still_sends_the_queue_since_anilist_answered(offline):
    client, service, queue = offline
    service.update("/other/Show 2 - 02.mkv", episode(2, anime_id=2, name="Other"))
    client.down = False
    with pytest.raises(SkipUpdate, match="Already recorded"):
        service.update(PATH, episode(3))
    assert client.saves == [(2, Status.CURRENT, 2)]
    assert not queue.exists()


def test_the_message_counts_the_queued_updates_that_were_given_up_on(offline):
    client, service, queue = offline
    service.update(PATH, episode(5))
    client.down = False
    client.by_id[1] = media(1, 12, entry={"status": "CURRENT", "progress": 8})
    outcome = service.update("/other/Show 2 - 02.mkv", episode(2, anime_id=2, name="Other"))
    assert outcome.warning
    assert outcome.message.endswith("· Queue: 1 dropped")
    assert not queue.exists()


def test_queued_episodes_of_one_anime_read_the_entry_once(offline):
    client, service, _ = offline
    service.update(PATH, episode(5))
    service.update(PATH, episode(6))
    client.down = False
    before = client.requests
    assert service.drain().sent == 2
    assert client.requests == before + 1


def test_failing_in_the_middle_keeps_the_rest(offline):
    client, service, queue = offline
    service.update(PATH, episode(5))
    service.update(PATH, episode(2, anime_id=2, name="Other"))
    client.down = False
    save = client.save_entry

    def die_on_second(anime_id, *args, **kwargs):
        if anime_id == 2:
            raise AniListError("rate limited", 429, retryable=True)
        return save(anime_id, *args, **kwargs)

    client.save_entry = die_on_second
    assert service.drain().sent == 1
    left = json.loads(queue.read_text())
    assert [(i["info"]["anime_id"], i["info"]["episode"]) for i in left] == [(2, 2)]


def test_killed_after_the_save_before_the_removal_sends_nothing_twice(offline):
    client, service, queue = offline
    service.update(PATH, episode(5))
    client.down = False

    def killed(*_):
        raise KeyboardInterrupt

    service.pending.remove = killed
    with pytest.raises(KeyboardInterrupt):
        service.drain()
    assert client.saves == [(1, Status.CURRENT, 5)]
    assert queue.exists()

    client.by_id[1] = media(1, 12, entry={"status": "CURRENT", "progress": 5})
    fresh = make(tmp_path := queue.parent, client)
    assert fresh.drain().sent == 0
    assert client.saves == [(1, Status.CURRENT, 5)]
    assert not (tmp_path / "queue.json").exists()


def test_an_unexpected_failure_keeps_the_item_and_does_not_block_the_rest(offline):
    client, service, queue = offline
    service.update(PATH, episode(5))
    service.update(PATH, episode(2, anime_id=2, name="Other"))
    client.down = False
    media_by_id = client.media_by_id
    client.media_by_id = lambda i: (_ for _ in ()).throw(KeyError("odd")) if i == 1 else media_by_id(i)

    assert service.drain().sent == 1
    assert [i["info"]["anime_id"] for i in json.loads(queue.read_text())] == [1]
    assert service.update(PATH, episode(5, anime_id=2, name="Other")) is not None


class Shared(RecordingClient):
    """Two runs on one AniList account; `between` runs once after an entry is read and before it is saved."""

    entry = None
    between = None

    def media_by_id(self, anime_id):
        read = media(anime_id, 12, entry=dict(self.entry))
        between, self.between = self.between, None
        if between:
            between()
        return read

    def save_entry(self, anime_id, status=None, progress=None, score=None):
        self.entry.update(status=status, progress=progress)
        return dict(self.entry)


class Offline(Flaky):
    """Also fails to search while `down`, so nothing new can be detected."""

    def search(self, title, year, formats):
        if self.down:
            raise self.error
        return super().search(title, year, formats)


@pytest.fixture
def undetected(tmp_path):
    client = Offline(user=[media(1, 12, entry=ENTRY)], by_id={1: media(1, 12, entry=ENTRY)})
    client.down = True
    return client, make(tmp_path, client), tmp_path / "queue.json"


def test_an_update_detects_the_anime_itself_when_it_was_not(undetected):
    client, service, _ = undetected
    client.down = False
    outcome = service.update(PATH, None)
    assert (outcome.info.anime_id, outcome.info.current_progress) == (1, 5)
    assert client.saves == [(1, Status.CURRENT, 5)]
    assert (client.searches, client.requests) == (1, 0)  # the search already read the entry


def test_an_episode_that_could_not_be_detected_is_queued_by_its_path(undetected):
    client, service, queue = undetected
    outcome = service.update(PATH, None)
    assert "[Group] Show - 05 [1080p].mkv · Queued" in outcome.message
    assert json.loads(queue.read_text()) == [{"path": PATH, "info": None}]

    client.down = False
    outcome = service.update(PATH.replace("05", "06"), None)
    assert client.saves == [(1, Status.CURRENT, 5), (1, Status.CURRENT, 6)]
    assert outcome.message.endswith("· Queue: 1 synced")
    assert not queue.exists()


def test_a_path_queued_while_down_is_detected_after_the_next_detection(undetected):
    client, service, queue = undetected
    service.update(PATH, None)
    client.down = False
    service.info("/anime/Show - 06.mkv")
    assert client.saves == [(1, Status.CURRENT, 5)]
    assert not queue.exists()


def test_a_queued_path_still_waits_while_anilist_is_down(undetected):
    _, service, queue = undetected
    service.update(PATH, None)
    service.update(PATH, None)
    assert service.drain().waiting
    assert len(json.loads(queue.read_text())) == 1


def test_a_file_that_is_no_episode_is_not_queued(undetected):
    _, service, queue = undetected
    with pytest.raises(SkipUpdate, match="an extra"):
        service.update("/anime/Show - NCOP.mkv", None)
    assert not queue.exists()


def test_a_queued_path_that_is_not_on_anilist_is_dropped(undetected):
    client, service, queue = undetected
    service.update(PATH, None)
    client.down, client.user = False, []
    assert service.drain().dropped == 1
    assert not queue.exists()


def test_an_update_during_another_runs_drain_does_not_lower_the_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_module, "LOCK_WAIT", 0.1)
    draining, updating = Shared(), Shared()
    draining.entry = updating.entry = {"status": "CURRENT", "progress": 4}
    service, other = make(tmp_path, draining), make(tmp_path, updating)
    service.pending.add(PATH, episode(5))

    draining.between = lambda: other.update(PATH, episode(6))
    service.drain()
    assert draining.entry["progress"] == 5

    other.drain()
    assert draining.entry["progress"] == 6
    assert not (tmp_path / "queue.json").exists()


def test_a_missing_token_keeps_the_queue(offline):
    client, service, queue = offline
    service.update(PATH, episode(5))
    client.down = False
    client.save_entry = lambda *_a, **_k: (_ for _ in ()).throw(AniListError("No AniList token found.", 401))
    assert service.drain().sent == 0
    assert queue.exists()


def without_token(monkeypatch):
    """The real client with no token: AniList answers, but without the user's list."""
    client = AniListClient(None)
    monkeypatch.setattr(client, "_post", lambda *_: {"Media": media(1, 12)})
    return client


def test_the_queue_waits_for_a_token(tmp_path, monkeypatch):
    service = make(tmp_path, without_token(monkeypatch))
    service.pending.add(PATH, episode(5))
    assert service.drain().dropped == 0
    assert len(service.pending.items()) == 1


def test_an_episode_watched_without_a_token_is_queued_and_says_so(tmp_path, monkeypatch):
    service = make(tmp_path, without_token(monkeypatch))
    with pytest.raises(AniListError, match=r"Episode 5 · Queued · No AniList token found"):
        service.update(PATH, episode(5))
    assert len(service.pending.items()) == 1


def test_an_episode_watched_with_an_expired_token_is_queued_and_says_so(tmp_path):
    client = Flaky(AniListError("Invalid token", 401), by_id={1: media(1, 12, entry=ENTRY)})
    client.down = True
    service = make(tmp_path, client)
    for number in (5, 6):
        with pytest.raises(AniListError, match=rf"^Show 1 · Episode {number} · Queued · Invalid token$"):
            service.update(PATH, episode(number))
    client.down = False
    service.drain()
    assert client.saves == [(1, Status.CURRENT, 5), (1, Status.CURRENT, 6)]


def test_correction_made_after_the_outage_redirects_the_queued_episode(offline):
    client, service, _ = offline
    service.update(PATH, episode(5))
    client.down = False
    client.by_id[2] = media(2, 12, entry={"status": "CURRENT", "progress": 1})
    service.cache.put(PATH, episode(5, anime_id=2), corrected=True)
    service.drain()
    assert client.saves == [(2, Status.CURRENT, 5)]


def test_a_correction_is_kept_when_anilist_refuses_its_status(offline):
    client, service, queue = offline
    client.down = False
    detected = episode(5)

    def refuse(*_args, **_kwargs):
        raise AniListError("Too Many Requests.", 429, retryable=True)

    save, client.save_entry = client.save_entry, refuse
    with pytest.raises(AniListError, match="Too Many"):
        service.correct(PATH, detected, Correction(2, episode=3, status=Status.PAUSED))
    client.save_entry = save

    # mpv still holds the detection, as the response was an error
    fresh = make(queue.parent, client)
    fresh.update(PATH, detected)
    assert client.saves == [(2, Status.CURRENT, 3)]


def test_a_correction_that_cannot_be_written_says_so(detected, monkeypatch):
    client, service, info = detected
    client.by_id[2] = media(2, 24)

    def refuse(*_):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(cache_module, "_write_json", refuse)
    outcome = service.correct(PATH, info, Correction(2))
    assert outcome.info.anime_id == 2
    assert outcome.warning
    assert outcome.message.startswith("Temporary mapping (cache write failed)")


def test_an_update_that_can_be_neither_sent_nor_queued_says_so(offline, monkeypatch):
    _, service, _ = offline

    def refuse(*_):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(cache_module, "_write_json", refuse)
    with pytest.raises(
        AniListError, match=r"Show 1 · Episode 5 · Not saved or queued.*maintenance.*Permission denied"
    ):
        service.update(PATH, episode(5))


def test_correct_sends_the_queue_after_applying_the_correction(offline):
    client, service, queue = offline
    service.update(PATH, episode(5))
    client.down = False
    client.by_id[1] = media(1, 12, entry=ENTRY)
    service.correct(PATH, episode(5), Correction(1, status=Status.PAUSED))
    assert (1, Status.CURRENT, 5) in client.saves
    assert not queue.exists()


def test_a_broken_queue_file_does_not_break_the_action(offline):
    client, service, queue = offline
    client.down = False
    queue.write_text("{not json", encoding="utf-8")
    assert service.drain().sent == 0
    queue.write_text(json.dumps([{"path": 3}, {"path": PATH, "info": [1]}, "x"]), encoding="utf-8")
    assert service.drain().sent == 0


def test_update_on_the_outage_403_is_queued(tmp_path):
    client = Flaky(AniListError("temporarily disabled", 403, retryable=True), by_id={1: media(1, 12, entry=ENTRY)})
    service = make(tmp_path, client)
    client.down = True
    assert "· Queued" in service.update(PATH, episode(5)).message
    assert (tmp_path / "queue.json").exists()


def test_a_stale_cache_hit_that_cannot_be_refreshed_is_still_detected(tmp_path):
    client = Flaky(by_id={1: media(1, 12, entry=ENTRY)})
    service = make(tmp_path, client, cache_mode="SLIDING")
    service.cache.put(PATH, replace(episode(5), total_episodes=None))
    service.pending.add(PATH, episode(4))
    client.down = True

    info = service.info(PATH).info
    assert (info.anime_id, info.episode) == (1, 5)
    assert client.requests == 1  # the refresh; nothing was sent after it failed
    assert service.pending.items()


@pytest.mark.parametrize("correction", [Correction(2), Correction(1, episode=13)])
def test_a_correction_past_the_last_episode_is_refused(tmp_path, correction):
    entry = {"status": "CURRENT", "progress": 1}
    client = RecordingClient(by_id={2: media(2, 12, entry=entry)})
    service = make(tmp_path, client)
    with pytest.raises(SkipUpdate, match=r"out of range .*1-12"):
        service.correct(PATH, episode(13), correction)
    assert service.cache.get(PATH, "Show") is None


def test_a_queued_update_anilist_refuses_for_good_is_dropped(offline):
    client, service, queue = offline
    service.update(PATH, episode(5))
    client.error = AniListError("bad", 400)
    assert service.drain().dropped == 1
    assert not queue.exists()


def test_a_corrected_entry_gets_its_episode_count_later(tmp_path):
    client = RecordingClient(by_id={1: media(1, 12, entry=ENTRY)})
    service = make(tmp_path, client)
    service.cache.put(PATH, replace(episode(5), total_episodes=None), corrected=True)
    assert service.info(PATH).info.total_episodes == 12
    assert make(tmp_path, client).cache.get(PATH, "Show").total_episodes == 12


def test_the_message_names_a_changed_status(tmp_path):
    client = RecordingClient(by_id={1: media(1, 12, entry={"status": "PLANNING", "progress": 0})})
    outcome = make(tmp_path, client).update(PATH, episode(1))
    assert outcome.message == "Show 1 · 1/12 · Watching"


def test_detecting_updating_and_correcting_with_the_requests_lua_sends(monkeypatch, tmp_path):
    client = RecordingClient(
        user=[media(1, 12, entry=ENTRY)], by_id={1: media(1, 12, entry=ENTRY), 2: media(2, 24)}
    )
    monkeypatch.setattr(AniListClient, "from_token_file", lambda: client)
    monkeypatch.setattr(cli, "Cache", lambda options: Cache(options, tmp_path / "cache.json"))
    monkeypatch.setattr(cli, "Pending", lambda: Pending(tmp_path / "queue.json"))
    options = {
        "SET_COMPLETED_TO_REWATCHING_ON_FIRST_EPISODE": False,
        "UPDATE_PROGRESS_WHEN_REWATCHING": True,
        "SET_TO_COMPLETED_AFTER_LAST_EPISODE_CURRENT": True,
        "SET_TO_COMPLETED_AFTER_LAST_EPISODE_REWATCHING": True,
        "ADD_ENTRY_IF_MISSING": False,
        "CACHE_REFRESH_RATE": 24,
        "CACHE_MODE": "NORMAL",
    }

    def send(action, **fields):
        response = cli.handle({"action": action, "path": PATH, "options": options, **fields})
        assert response["ok"], response["message"]
        # As mpv passes it on: without the null fields
        return {k: v for k, v in json.loads(json.dumps(response["info"])).items() if v is not None}

    info = send("info")
    info = send("update", info=info)
    assert client.saves == [(1, "CURRENT", 5)]
    info = send("correct", info=info, correction={"anime_id": 2, "episode": 7, "status": "PAUSED", "score": 8.5})
    assert (client.saves[1:], client.scores) == ([(2, "PAUSED", None)], [8.5])
    assert send("info", info=[])["episode"] == info["episode"] == 7


def test_new_episode_count_rules_out_a_cached_episode(tmp_path):
    client = RecordingClient(by_id={1: media(1, 12, entry=ENTRY)})
    service = make(tmp_path, client)
    service.cache.put(PATH, replace(episode(5), total_episodes=None))
    path = PATH.replace("05", "13")
    detected = service.info(path).info
    assert detected.episode == 13
    with pytest.raises(SkipUpdate, match="out of range"):
        service.update(path, detected)
    assert not client.saves


def test_two_live_updates_do_not_lower_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_module, "LOCK_WAIT", 0.1)
    older, newer = Shared(), Shared()
    older.entry = newer.entry = {"status": "CURRENT", "progress": 4}
    service, other = make(tmp_path, older), make(tmp_path, newer)
    older.between = lambda: other.update(PATH, episode(6))
    service.update(PATH, episode(5))
    other.drain()
    assert older.entry["progress"] == 6


def test_detection_before_a_queue_drain_cannot_lower_progress(tmp_path):
    client = RecordingClient(user=[media(1, 12, entry=ENTRY)], by_id={1: media(1, 12, entry=ENTRY)})
    service = make(tmp_path, client)

    def search(*_args):
        client.by_id[1]["mediaListEntry"] = {"status": "CURRENT", "progress": 6}
        service.pending.add(PATH, episode(5))
        return client.user, []

    client.search = search
    service.info(PATH)
    assert not client.saves


@pytest.mark.parametrize("entry", [{}, {"status": "CURRENT", "progress": None}, {"progress": 9}, "missing"])
def test_partial_list_state_cannot_overwrite_progress(tmp_path, monkeypatch, entry):
    incomplete = media(1, 12, entry=entry)
    if entry == "missing":
        del incomplete["mediaListEntry"]
    client = AniListClient("token")
    saves = []

    def respond(_query, variables):
        if "mediaId" in variables:
            saves.append(variables)
            return {"SaveMediaListEntry": ENTRY}
        return {"Media": incomplete}

    monkeypatch.setattr(client, "_post", respond)
    service = make(tmp_path, client, add_entry_if_missing=True)
    service.update(PATH, episode(5))
    assert not saves
    assert service.pending.items() == [(PATH, episode(5))]


@pytest.mark.parametrize(
    "saved", [{}, {"status": "CURRENT", "progress": None}, ENTRY, {"status": "UNKNOWN", "progress": 5}]
)
def test_unconfirmed_save_is_queued(tmp_path, monkeypatch, saved):
    client = AniListClient("token")
    responses = iter([{"Media": media(1, 12, entry=ENTRY)}, {"SaveMediaListEntry": saved}])
    monkeypatch.setattr(client, "_post", lambda *_: next(responses))
    service = make(tmp_path, client)
    assert "Queued" in service.update(PATH, episode(5)).message
    assert service.pending.items() == [(PATH, episode(5))]


def test_queue_from_before_covers_is_removed_after_sync(tmp_path):
    client = RecordingClient(by_id={1: media(1, 12, entry=ENTRY)})
    service = make(tmp_path, client)
    queue = tmp_path / "queue.json"
    old = episode(5).to_dict()
    del old["cover"]
    queue.write_text(json.dumps([{"path": PATH, "info": old}]), encoding="utf-8")
    assert service.drain().sent == 1
    assert not queue.exists()
    assert service.drain().sent == 0
    assert client.saves == [(1, Status.CURRENT, 5)]


@pytest.mark.parametrize("read_only", [True, False])
def test_update_without_lock_support(tmp_path, monkeypatch, read_only):
    client = RecordingClient(by_id={1: media(1, 12, entry=ENTRY)})
    service = make(tmp_path, client)
    original = type(tmp_path).open

    def open_file(path, *args, **kwargs):
        if path.name == "progress.lock":
            raise PermissionError
        return original(path, *args, **kwargs)

    def unsupported(*_args):
        raise OSError(errno.ENOLCK, "No locks available")

    if read_only:
        monkeypatch.setattr(type(tmp_path), "open", open_file)
    elif cache_module.os.name == "nt":
        monkeypatch.setattr(cache_module.msvcrt, "locking", unsupported)
    else:
        monkeypatch.setattr(cache_module.fcntl, "flock", unsupported)
    clock = SimpleNamespace(
        monotonic=time.monotonic, time=time.time, sleep=lambda _: pytest.fail("unexpected lock wait")
    )
    monkeypatch.setattr(cache_module, "time", clock)
    service.update(PATH, episode(5))
    assert client.saves == [(1, Status.CURRENT, 5)]


def test_save_uses_the_status_anilist_returns(tmp_path, monkeypatch):
    client = AniListClient("token")
    saved = {"status": "COMPLETED", "progress": 12}
    responses = iter([{"Media": media(1, 12, entry=ENTRY)}, {"SaveMediaListEntry": saved}])
    monkeypatch.setattr(client, "_post", lambda *_: next(responses))
    service = make(tmp_path, client, set_to_completed_after_last_episode_current=False)
    outcome = service.update(PATH, episode(12))
    assert outcome.info.current_status == Status.COMPLETED
    assert outcome.info.current_progress == 12
    assert not service.pending.items()


@pytest.mark.parametrize("chosen", [False, True])
@pytest.mark.parametrize("odd", [{"status": "CURRENT"}, {"progress": 9}, {"status": "PAUSED", "progress": None}])
def test_only_the_chosen_search_result_needs_valid_list_data(tmp_path, monkeypatch, chosen, odd):
    client = AniListClient("token")
    results = [
        media(1, 12, title="Show", entry=odd if chosen else ENTRY),
        media(2, 12, title="Unrelated", entry=ENTRY if chosen else odd),
    ]
    saves = []

    def respond(_query, variables):
        if "mediaId" in variables:
            saves.append(variables["mediaId"])
            return {"SaveMediaListEntry": {"status": "CURRENT", "progress": 5}}
        return {"User0": {"media": results}, "Global0": {"media": results}}

    monkeypatch.setattr(client, "_post", respond)
    service = make(tmp_path, client, add_entry_if_missing=True)
    service.update(PATH, None)
    assert saves == ([] if chosen else [1])
    assert service.pending.items() == ([(PATH, None)] if chosen else [])
