import pytest

from anilist_updater.errors import SkipUpdate
from anilist_updater.models import AnimeInfo, Options, Status
from anilist_updater.rules import Save, plan_update


def info(status=Status.CURRENT, progress=3, episode=4, total=12):
    return AnimeInfo(
        anime_id=1, episode=episode, current_progress=progress, total_episodes=total, current_status=status
    )


def test_next_episode_is_recorded():
    assert plan_update(info(), Options()) == [Save(Status.CURRENT, 4)]


@pytest.mark.parametrize("status", [Status.PLANNING, Status.PAUSED])
def test_planning_and_paused_become_current(status):
    assert plan_update(info(status, progress=0, episode=1), Options()) == [Save(Status.CURRENT, 1)]


@pytest.mark.parametrize("episode", [2, 3])
def test_old_episode_is_skipped(episode):
    with pytest.raises(SkipUpdate, match="Already recorded"):
        plan_update(info(episode=episode), Options())


@pytest.mark.parametrize("status", [Status.COMPLETED, Status.DROPPED])
def test_unmodifiable_status_is_skipped(status):
    with pytest.raises(SkipUpdate, match="Update skipped"):
        plan_update(info(status), Options())


def test_episode_zero_is_skipped():
    with pytest.raises(SkipUpdate, match="Episode 0"):
        plan_update(info(episode=0), Options())


@pytest.mark.parametrize(("flag", "completes"), [(True, True), (False, False)])
def test_last_episode_completes_when_enabled(flag, completes):
    options = Options(set_to_completed_after_last_episode_current=flag)
    expected = Status.COMPLETED if completes else Status.CURRENT
    assert plan_update(info(progress=11, episode=12), options) == [Save(expected, 12)]


def test_rewatching_keeps_status_and_records_new_episodes():
    assert plan_update(info(Status.REPEATING, progress=1, episode=2), Options()) == [Save(Status.REPEATING, 2)]


@pytest.mark.parametrize("episode", [2, 3])
def test_rewatching_an_old_episode_is_skipped(episode):
    with pytest.raises(SkipUpdate, match="Already recorded"):
        plan_update(info(Status.REPEATING, progress=3, episode=episode), Options())


def test_rewatching_disabled_skips():
    with pytest.raises(SkipUpdate):
        plan_update(info(Status.REPEATING), Options(update_progress_when_rewatching=False))


@pytest.mark.parametrize(("flag", "expected"), [(True, Status.COMPLETED), (False, Status.REPEATING)])
def test_the_last_episode_of_a_rewatch_completes_when_enabled(flag, expected):
    options = Options(set_to_completed_after_last_episode_rewatching=flag)
    planned = plan_update(info(Status.REPEATING, progress=11, episode=12), options)
    assert planned == [Save(expected, 12)]


def test_completed_first_episode_is_no_rewatch_by_default():
    with pytest.raises(SkipUpdate, match="Update skipped"):
        plan_update(info(Status.COMPLETED, progress=12, episode=1), Options())


def test_completed_first_episode_rewatch_takes_two_writes():
    options = Options(set_completed_to_rewatching_on_first_episode=True)
    planned = plan_update(info(Status.COMPLETED, progress=12, episode=1), options)
    assert planned == [Save(Status.REPEATING, 0), Save(None, 1)]


@pytest.mark.parametrize(("flag", "last_save"), [(True, Save(Status.COMPLETED, 1)), (False, Save(None, 1))])
def test_rewatching_a_single_episode_completes_when_enabled(flag, last_save):
    options = Options(
        set_completed_to_rewatching_on_first_episode=True, set_to_completed_after_last_episode_rewatching=flag
    )
    planned = plan_update(info(Status.COMPLETED, progress=1, episode=1, total=1), options)
    assert planned == [Save(Status.REPEATING, 0), last_save]


def test_missing_entry_needs_opt_in():
    missing = info(None, progress=None, episode=1)
    with pytest.raises(SkipUpdate, match="on your list"):
        plan_update(missing, Options())
    assert plan_update(missing, Options(add_entry_if_missing=True)) == [Save(Status.CURRENT, 1)]


def test_missing_single_episode_entry_is_added_completed():
    only = info(None, progress=None, episode=1, total=1)
    assert plan_update(only, Options(add_entry_if_missing=True)) == [Save(Status.COMPLETED, 1)]
