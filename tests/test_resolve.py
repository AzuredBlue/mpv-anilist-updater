from dataclasses import replace

import pytest
from fakes import SEASONS, FakeClient, media

from anilist_updater.errors import SkipUpdate
from anilist_updater.models import FileInfo, Status
from anilist_updater.parsing import parse_path
from anilist_updater.resolve import TIMES_SIGN, locate_episode, main_series, refresh, resolve


class ByTitleClient(FakeClient):
    """Finds entries only under the exact texts given, as AniList's search needs every word spelled its way."""

    def __init__(self, found):
        super().__init__()
        self.found = found

    def search(self, title, year, formats):
        return [], [m for m in self.found.get(title, []) if m["format"] in formats]


def test_main_series_follows_sequels_in_order():
    shuffled = [SEASONS[0], SEASONS[2], SEASONS[1]]
    assert [m["id"] for m in main_series(shuffled)] == [1, 2, 3]


def test_main_series_skips_movies_but_keeps_following():
    movie = media(10, 1, fmt="MOVIE", sequel=2)
    first = media(1, 12, sequel=10)
    assert [m["id"] for m in main_series([first, movie, SEASONS[1]])] == [1, 2]


def test_main_series_stops_at_cycles_and_missing_sequels():
    looping = [media(1, 12, sequel=2), media(2, 12, sequel=1)]
    assert [m["id"] for m in main_series(looping)] == [1, 2]
    assert [m["id"] for m in main_series([media(1, 12, sequel=99)])] == [1]


def test_main_series_ignores_shorts_next_to_a_full_series():
    short = media(1, 12, duration=3)
    assert main_series([short]) == [short]
    assert [m["id"] for m in main_series([short, SEASONS[0]])] == [1]
    full = media(5, 12, sequel=6)
    assert [m["id"] for m in main_series([media(6, 12, fmt="TV_SHORT", prequel=5), full])] == [5]


def test_main_series_of_shorts_is_followed_across_a_movie():
    s1 = media(1, 12, fmt="TV_SHORT", duration=12, sequel=2)
    s2 = media(2, 12, fmt="TV_SHORT", duration=12, sequel=3, prequel=1)
    movie = media(3, 1, fmt="MOVIE", duration=112, sequel=4, prequel=2)
    s3 = media(4, 11, fmt="TV_SHORT", duration=12, prequel=3)
    assert [m["id"] for m in main_series([s3, movie, s2, s1], "Show")] == [1, 2, 4]
    info = resolve(FakeClient(everything=[s3, movie, s2, s1]), FileInfo("Show", 25))
    assert (info.anime_id, info.episode) == (4, 1)


def test_resolve_bare_title_of_shorts_goes_to_the_first_season():
    s1 = media(1, 12, fmt="TV_SHORT", duration=2, sequel=2)
    s2 = media(2, 12, fmt="TV_SHORT", duration=2, prequel=1)
    assert resolve(FakeClient(everything=[s2, s1]), FileInfo("Show", 5)).anime_id == 1


@pytest.mark.parametrize(
    ("absolute", "season", "relative"),
    [(1, 1, 1), (12, 1, 12), (13, 2, 1), (36, 2, 24), (37, 3, 1), (200, 3, 164)],
)
def test_locate_episode(absolute, season, relative):
    found, episode = locate_episode(SEASONS, absolute)
    assert (found["id"], episode) == (season, relative)


def test_locate_episode_past_known_seasons():
    assert locate_episode(SEASONS[:2], 37) is None
    assert locate_episode(None, 1) is None


def test_resolve_prefers_user_list_and_reads_entry():
    entry = {"status": "CURRENT", "progress": 3}
    client = FakeClient(user=[media(1, 12, entry=entry)], everything=[media(9, 12)])
    info = resolve(client, FileInfo("Show", 4))
    assert (info.anime_id, info.episode, info.current_progress, info.current_status) == (1, 4, 3, Status.CURRENT)
    assert (info.guessed_name, info.absolute_episode) == ("Show", 4)


def test_resolve_absolute_episode_across_seasons():
    client = FakeClient(user=SEASONS)
    info = resolve(client, FileInfo("Show", 15))
    assert (info.anime_id, info.episode, info.absolute_episode) == (2, 3, 15)


def test_resolve_falls_back_to_global_when_user_list_lacks_seasons():
    client = FakeClient(user=SEASONS[:1], everything=SEASONS)
    assert resolve(client, FileInfo("Show", 15)).anime_id == 2


def test_resolve_nothing_found_for_a_title_with_marks():
    """ "Magical Taruruuto-kun Movie 3 Sukisuki Takoyaki!" found nothing and indexed the empty results."""
    with pytest.raises(SkipUpdate, match="Couldn't find"):
        resolve(FakeClient(), FileInfo("Sukisuki Takoyaki", 1, marks="!"))


def test_resolve_absolute_episode_out_of_range():
    with pytest.raises(SkipUpdate, match="No valid seasons"):
        resolve(FakeClient(user=SEASONS[:2]), FileInfo("Show", 99))


def test_refresh_fills_episode_count_and_drops_progress_without_entry():
    client = FakeClient(by_id={1: media(1, 12)})
    base = resolve(
        FakeClient(user=[media(1, None, entry={"status": "CURRENT", "progress": 2})]), FileInfo("Show", 3)
    )
    refreshed = refresh(client, base)
    assert (refreshed.total_episodes, refreshed.current_progress, refreshed.current_status) == (12, None, None)


def test_mal_id_and_cover_follow_the_resolved_and_refreshed_anime():
    info = resolve(FakeClient(user=[media(1, 12, mal=100)]), FileInfo("Show", 3))
    assert (info.mal_id, info.cover) == (100, "1.jpg")
    other = refresh(FakeClient(by_id={2: media(2, 24, mal=200)}), info, 2)
    assert (other.mal_id, other.cover) == (200, "2.jpg")
    assert refresh(FakeClient(by_id={2: media(2, 24)}), info, 2).mal_id is None


def test_refresh_to_another_anime_drops_old_progress():
    client = FakeClient(by_id={2: media(2, 24)})
    base = resolve(
        FakeClient(user=[media(1, 12, entry={"status": "CURRENT", "progress": 2})]), FileInfo("Show", 3)
    )
    switched = refresh(client, base, 2)
    assert (switched.anime_id, switched.current_progress, switched.current_status) == (2, None, None)


class TitleClient(FakeClient):
    """Only the base title is known to AniList; later seasons carry other names."""

    def search(self, title, year, formats):
        return ([], []) if title.endswith("Season 2") else (self.user, self.everything)


def test_resolve_counts_sequels_when_the_season_title_is_unknown():
    info = resolve(TitleClient(everything=SEASONS), FileInfo("Show", 3, season=2))
    assert (info.anime_id, info.episode, info.guessed_name) == (2, 3, "Show Season 2")


class UnnamedSeasonsClient(FakeClient):
    """AniList knows the show, but no title ending in a season number."""

    def search(self, title, year, formats):
        return ([], []) if "Season" in title else ([], self.everything)


def test_resolve_folder_season_not_on_anilist_counts_from_the_first_season():
    seasons = [media(1, 12, sequel=2), media(2, 12, sequel=3), media(3, 12)]
    info = resolve(UnnamedSeasonsClient(everything=seasons), FileInfo("Show", 30, season=3, folder_season=True))
    assert (info.anime_id, info.episode, info.guessed_name) == (3, 6, "Show Season 3")


def test_resolve_folder_season_not_on_anilist_is_not_guessed_from_the_first_season():
    seasons = [media(1, 12, sequel=2), media(2, 12)]
    with pytest.raises(SkipUpdate, match="Couldn't find"):
        resolve(UnnamedSeasonsClient(everything=seasons), FileInfo("Show", 3, season=5, folder_season=True))


def test_resolve_season_beyond_the_known_ones_is_not_found():
    with pytest.raises(SkipUpdate, match="Couldn't find"):
        resolve(TitleClient(everything=SEASONS[:1]), FileInfo("Show", 1, season=2))


def test_resolve_later_season_prefers_a_real_season_over_its_specials():
    client = FakeClient(everything=[media(5, 3, fmt="SPECIAL"), media(2, 12)])
    assert resolve(client, FileInfo("Show", 3, season=2)).anime_id == 2
    assert resolve(client, FileInfo("Show", 3, season=2, part=1)).anime_id == 2


def test_resolve_keeps_the_first_result_when_the_file_names_a_part_or_a_format():
    client = FakeClient(everything=[media(5, 3, fmt="SPECIAL"), media(2, 12)])
    assert resolve(client, FileInfo("Show", 1, season=2, part=2)).anime_id == 5
    assert resolve(client, FileInfo("Show", 1, season=2, media_format="SPECIAL")).anime_id == 5


class NumberedClient(FakeClient):
    """AniList knows "Show" as a short series, so episode 100 fits no season; `answer` is what "Show 100" finds."""

    def __init__(self, answer):
        super().__init__()
        self.answer, self.queries = answer, []

    def search(self, title, year, formats):
        self.queries.append(title)
        return ([], self.answer) if title == "Show 100" else ([], [media(1, 12)])


def test_resolve_title_ending_in_a_number_is_found_again_with_it():
    info = resolve(NumberedClient([media(100, 12)]), FileInfo("Show", 100))
    assert (info.anime_id, info.episode, info.absolute_episode, info.guessed_name) == (100, 1, 100, "Show")


def test_resolve_title_with_another_number_is_not_taken_for_the_episode_number():
    client = NumberedClient([media(7, 12)])
    with pytest.raises(SkipUpdate, match="No valid seasons"):
        resolve(client, FileInfo("Show", 100))
    assert list(dict.fromkeys(client.queries)) == ["Show", "Show 100"]


class RecordingClient(FakeClient):
    def __init__(self):
        super().__init__()
        self.queries = []

    def search(self, title, year, formats):
        self.queries.append(title)
        return super().search(title, year, formats)


def test_resolve_title_not_found_at_all_is_not_searched_again_with_the_episode_number():
    client = RecordingClient()
    with pytest.raises(SkipUpdate, match="Couldn't find"):
        resolve(client, FileInfo("Show", 2))
    assert client.queries == ["Show"]


class OutOfRangeClient(FakeClient):
    """ "Show" is found, but its one season is too short for the episode; "Show 13" names another entry."""

    def search(self, title, year, formats):
        return ([], [media(13, 12)]) if title == "Show 13" else ([], [media(1, 12)])


def test_resolve_small_episode_past_the_seasons_is_read_as_part_of_the_title():
    info = resolve(OutOfRangeClient(), FileInfo("Show", 13))
    assert (info.anime_id, info.episode, info.absolute_episode) == (13, 1, 13)


class SpecialsOnlyClient(FakeClient):
    """ "Show Season 2" matches only the specials; the plain title finds the whole series."""

    def search(self, title, year, formats):
        return ([], [media(5, 3, fmt="SPECIAL")]) if title == "Show Season 2" else ([], SEASONS)


def test_resolve_later_season_with_only_specials_found_counts_sequels():
    assert resolve(SpecialsOnlyClient(), FileInfo("Show", 3, season=2)).anime_id == 2


def test_resolve_later_season_with_only_specials_found_and_no_sequels_keeps_them():
    client = FakeClient(everything=[media(5, 3, fmt="SPECIAL")])
    assert resolve(client, FileInfo("Show", 1, season=2)).anime_id == 5


class FormatClient(FakeClient):
    def __init__(self):
        super().__init__(everything=[media(1, 12)])
        self.formats = None

    def search(self, title, year, formats):
        self.formats = formats
        return super().search(title, year, formats)


def test_resolve_tv_hint_searches_tv_and_short_series():
    client = FormatClient()
    resolve(client, FileInfo("Show", 1, media_format="TV"))
    assert client.formats == ["TV", "TV_SHORT"]


class YearClient(FakeClient):
    """The year filter leaves one season of the chain."""

    def search(self, title, year, formats):
        return ([], [SEASONS[1]]) if year else ([], SEASONS)


def test_resolve_keeps_the_year_when_the_episode_fits():
    assert resolve(YearClient(), FileInfo("Show", 5, year=2023)).anime_id == 2


class RankedClient(FakeClient):
    """AniList ranks the last season first."""

    def __init__(self, seasons):
        super().__init__(everything=[seasons[-1], *seasons[:-1]])


def test_resolve_absolute_episode_starts_at_the_first_season_not_the_best_result():
    client = RankedClient([media(1, 12, sequel=2), media(2, 12, sequel=3, prequel=1), media(3, 12, prequel=2)])
    assert [(r.anime_id, r.episode) for r in (resolve(client, FileInfo("Show", e)) for e in (15, 30))] == [
        (2, 3),
        (3, 6),
    ]


def _three(**entries):
    return [
        media(i, 12, sequel=i + 1 if i < 3 else None, prequel=i - 1 or None, entry=entries.get(f"s{i}"))
        for i in (1, 2, 3)
    ]


def test_resolve_bare_title_goes_to_the_first_season_not_the_best_result():
    info = resolve(RankedClient(_three()), FileInfo("Show", 5))
    assert (info.anime_id, info.episode) == (1, 5)


def test_resolve_bare_title_stops_at_the_season_being_watched():
    current = {"status": "CURRENT", "progress": 4}
    done = {"status": "COMPLETED", "progress": 12}
    assert resolve(RankedClient(_three(s1=done, s2=done, s3=current)), FileInfo("Show", 5)).anime_id == 3
    assert resolve(RankedClient(_three(s2=current)), FileInfo("Show", 5)).anime_id == 2


def test_resolve_bare_title_walks_through_seasons_missing_from_the_list():
    seasons = _three(s1={"status": "CURRENT", "progress": 4}, s3={"status": "PLANNING", "progress": 0})
    client = FakeClient(user=[seasons[2], seasons[0]], everything=[seasons[2], seasons[1], seasons[0]])
    assert resolve(client, FileInfo("Show", 5)).anime_id == 1


def test_resolve_season_in_the_file_is_not_walked_back():
    info = resolve(RankedClient(_three()), FileInfo("Show", 5, season=3))
    assert (info.anime_id, info.episode) == (3, 5)


def test_resolve_absolute_episode_counts_from_the_entry_the_file_names():
    seasons = [media(1, 12, sequel=2), media(2, 12, sequel=3, prequel=1), media(3, 12, prequel=2)]
    client = FakeClient(everything=seasons[1:])
    info = resolve(client, FileInfo("Show", 13, season=2))
    assert (info.anime_id, info.episode) == (3, 1)


def test_main_series_does_not_walk_back_to_an_entry_with_another_name():
    old = media(1, 12, sequel=2, title="Bleach")
    new = media(2, 13, prequel=1, title="Bleach: Thousand-Year Blood War")
    assert [m["id"] for m in main_series([new, old], "Bleach Thousand Year Blood War")] == [2]
    assert [m["id"] for m in main_series([new, old], "Bleach")] == [1, 2]


def test_main_series_stops_at_several_prequels():
    a, b = media(1, 12, sequel=3), media(2, 12, sequel=3)
    last = media(3, 12)
    last["relations"]["edges"] = [{"relationType": "PREQUEL", "node": {"id": i, "format": "TV"}} for i in (1, 2)]
    assert [m["id"] for m in main_series([last, a, b], "Show")] == [3]


def test_main_series_picks_the_sequel_named_like_the_title():
    first = media(1, 12, sequel=2, title="Show")
    first["relations"]["edges"].append({"relationType": "SEQUEL", "node": {"id": 3, "format": "TV"}})
    named, other = media(2, 12, prequel=1, title="Show 2"), media(3, 12, prequel=1, title="Other")
    assert [m["id"] for m in main_series([first, other, named], "Show")] == [1, 2]
    assert [m["id"] for m in main_series([first, other, named])] == [1]


class UndatedClient(FakeClient):
    """The year filter drops the first cour."""

    def __init__(self):
        super().__init__()
        self.years = []

    def search(self, title, year, formats):
        self.years.append(year)
        return ([], SEASONS[1:]) if year else ([], SEASONS)


def test_resolve_year_that_drops_the_first_season_is_searched_without_it():
    client = UndatedClient()
    info = resolve(client, FileInfo("Show", 40, year=2023))
    assert (info.anime_id, info.episode) == (3, 4)
    assert client.years == [2023, None]


def test_resolve_absolute_episode_does_not_count_a_movie_between_seasons():
    movie = media(10, 1, fmt="MOVIE", sequel=2, prequel=1)
    seasons = [media(1, 12, sequel=10), movie, media(2, 12, prequel=10)]
    client = FakeClient(everything=seasons)
    assert [(i.anime_id, i.episode) for i in (resolve(client, FileInfo("Show", e)) for e in (12, 13, 24))] == [
        (1, 12),
        (2, 1),
        (2, 12),
    ]
    with pytest.raises(SkipUpdate):
        resolve(client, FileInfo("Show", 25))


def test_resolve_user_list_hit_that_does_not_name_the_title_loses_to_the_global_one():
    client = FakeClient(user=[media(9, 12, title="Other Show")], everything=[media(1, 13, title="K-ON!")])
    assert resolve(client, FileInfo("K ON", 2)).anime_id == 1


def test_resolve_user_list_is_kept_when_both_name_the_title_alike():
    client = FakeClient(user=[media(9, 12, title="Show Two")], everything=[media(1, 12, title="Show Three")])
    assert resolve(client, FileInfo("Show", 2)).anime_id == 9
    client = FakeClient(user=[media(9, 12, title="Show")], everything=[media(1, 12, title="Show")])
    assert resolve(client, FileInfo("Show", 2)).anime_id == 9


def test_resolve_entry_called_exactly_like_the_title_goes_before_longer_ones():
    fan_letter = media(1, 1, fmt="SPECIAL", title="Show Fan Letter")
    client = FakeClient(everything=[fan_letter, media(2, 100, title="Show")])
    assert resolve(client, FileInfo("Show", 1)).anime_id == 2


class AliasClient(FakeClient):
    """AniList needs every word, and knows the show by a shorter name."""

    def search(self, title, year, formats):
        return ([], [media(1, 12, title="Hai to Gensou no Grimgar")]) if title == "Hai to Gensou" else ([], [])


def test_resolve_title_with_an_extra_subtitle_is_searched_shortened():
    assert resolve(AliasClient(), FileInfo("Hai to Gensou Ashes and Illusions", 1)).anime_id == 1


def test_resolve_shortened_search_keeps_at_least_two_words():
    client = ByTitleClient({"Grimgar": [media(1, 12, title="Grimgar")]})
    with pytest.raises(SkipUpdate, match="Couldn't find"):
        resolve(client, FileInfo("Grimgar Ashes", 1))


class GraphClient(FakeClient):
    """Search finds the latest season only; the earlier ones come by ID."""

    def __init__(self, found, seasons):
        super().__init__(everything=found)
        self.seasons = {m["id"]: m for m in seasons}

    def related(self, ids):
        return {i: self.seasons[i] for i in ids if i in self.seasons}

    def search(self, title, year, formats):
        return ([], self.everything) if title == "Show Bloom" else ([], [])


BLOOM = [media(1, 12), media(2, 12, sequel=3, prequel=1), media(3, 12, prequel=2, title="Show Bloom")]


def test_resolve_season_in_the_title_is_checked_by_counting_the_seasons_before_it():
    client = GraphClient(BLOOM[2:], BLOOM)
    assert resolve(client, FileInfo("Show Bloom", 1, season=3)).anime_id == 3


def test_resolve_title_naming_a_later_season_exactly_wins_over_the_season_number():
    assert resolve(GraphClient(BLOOM[2:], BLOOM), FileInfo("Show Bloom", 1, season=2)).anime_id == 3


def test_resolve_shortened_title_is_not_taken_for_a_season_it_is_not():
    with pytest.raises(SkipUpdate):
        resolve(GraphClient(BLOOM[:1], BLOOM), FileInfo("Show Bloom", 1, season=3))


def test_main_series_fetches_the_relations_the_results_lack():
    seasons = [media(1, 12, sequel=2), media(2, 12, prequel=1)]
    assert [m["id"] for m in main_series(seasons[:1], fetch=lambda _ids: {2: seasons[1]})] == [1, 2]


def test_resolve_absolute_number_beside_the_episode_picks_the_season_it_falls_in():
    client = FakeClient(everything=SEASONS)
    assert (info := resolve(client, FileInfo("Show", 3, season=1, absolute=15))).anime_id == 2
    assert (info.episode, info.absolute_episode) == (3, 3)


def test_resolve_absolute_number_in_one_long_entry_is_that_entry():
    client = FakeClient(everything=[media(1, 170)])
    assert (info := resolve(client, FileInfo("Show", 12, season=2, absolute=63))).anime_id == 1
    assert info.episode == 63


def test_resolve_episode_past_the_first_hit_is_found_in_a_remake_of_the_same_name():
    client = FakeClient(everything=[media(1, 14, title="Show"), media(2, 28, title="Show (2009)")])
    assert resolve(client, FileInfo("Show", 16)).anime_id == 2
    assert resolve(client, FileInfo("Show", 2)).anime_id == 1


def test_resolve_special_with_a_tv_slot_number_is_the_only_episode_of_its_entry():
    client = FakeClient(everything=[media(5, 1, fmt="OVA", title="Show Special")])
    info = resolve(client, FileInfo("Show", 14, media_format="SPECIAL"))
    assert (info.anime_id, info.episode) == (5, 1)


def test_resolve_ova_searches_its_own_format_and_the_special_one_only_when_it_finds_nothing():
    client = FormatClient()
    resolve(client, FileInfo("Show", 1, media_format="OVA"))
    assert client.formats == ["OVA"]

    class OtherKindClient(FakeClient):
        def search(self, title, year, formats):
            return ([], [media(5, 1, fmt="SPECIAL", title="Show")]) if formats == ["SPECIAL", "ONA"] else ([], [])

    assert resolve(OtherKindClient(), FileInfo("Show", 1, media_format="OVA")).anime_id == 5

    class BothClient(FakeClient):
        def search(self, title, year, formats):
            kind = formats[0]
            return ([], [media(5 if kind == "SPECIAL" else 6, 2, fmt=kind, title="Show")])

    assert resolve(BothClient(), FileInfo("Show", 1, media_format="OVA")).anime_id == 6


class ContinuedClient(FakeClient):
    """The season's own title finds that season only; the next one comes by ID."""

    def related(self, ids):
        return {3: media(3, 12, prequel=2)} if 3 in ids else {}

    def search(self, title, year, formats):
        return ([], [media(2, 12, sequel=3, prequel=1)]) if title == "Show Season 2" else ([], [])


def test_resolve_season_numbering_goes_on_into_the_next_entry():
    info = resolve(ContinuedClient(), FileInfo("Show", 20, season=2))
    assert (info.anime_id, info.episode, info.absolute_episode) == (3, 8, 20)
    assert resolve(ContinuedClient(), FileInfo("Show", 5, season=2)).anime_id == 2


ALT_NAME = ByTitleClient({"Other Name": [media(1, 12, title="Other Name")]})


def test_resolve_other_name_in_the_file_is_searched_when_the_title_finds_nothing():
    assert resolve(ALT_NAME, FileInfo("Primary Name", 1, alt_title="Other Name")).anime_id == 1
    with pytest.raises(SkipUpdate):
        resolve(ALT_NAME, FileInfo("Primary Name", 1))


def test_resolve_season_count_crosses_an_ova_between_seasons():
    seasons = [
        media(1, 12, sequel=2),
        media(2, 12, sequel=4, prequel=1),
        media(4, 1, fmt="OVA", sequel=3, prequel=2),
        media(3, 12, prequel=4, title="Show Bloom!! TV"),
    ]
    assert resolve(GraphClient(seasons[3:], seasons), FileInfo("Show Bloom", 1, season=3)).anime_id == 3


class PartClient(FakeClient):
    """ "Show Season 2 Part 2" finds the second part; its files go on numbering from the first."""

    def related(self, ids):
        return {1: media(1, 12, sequel=2), 2: media(2, 12, prequel=1, sequel=3), 3: media(3, 12, prequel=2)}

    def search(self, title, year, formats):
        return ([], [media(2, 12, prequel=1, sequel=3)]) if "Part 2" in title else ([], [])


def test_resolve_part_numbering_goes_on_from_the_earlier_part():
    assert (info := resolve(PartClient(), FileInfo("Show", 14, season=2, part=2))).anime_id == 2
    assert info.episode == 2
    assert resolve(PartClient(), FileInfo("Show", 5, season=2, part=2)).episode == 5


def test_resolve_shortened_search_is_not_a_guess_for_a_file_that_names_a_format():
    with pytest.raises(SkipUpdate):
        resolve(AliasClient(), FileInfo("Hai to Gensou Ashes and Illusions", 1, media_format="OVA"))


def test_resolve_one_word_other_name_is_too_vague_to_search():
    client = ByTitleClient({"Other": [media(1, 12, title="Other Name")]})
    with pytest.raises(SkipUpdate):
        resolve(client, FileInfo("Primary Name", 1, alt_title="Other"))


def test_resolve_tv_series_naming_the_title_goes_before_a_one_off_with_that_synonym():
    crossover = media(1, 1, fmt="ONA", title="Show x Town")
    crossover["synonyms"] = ["Show"]
    client = FakeClient(everything=[crossover, media(2, 13, title="Show Season 1")])
    assert resolve(client, FileInfo("Show", 1, season=1)).anime_id == 2
    assert resolve(client, FileInfo("Show", 1, media_format="ONA")).anime_id == 1


def test_resolve_entry_titled_exactly_like_the_search_stays_before_a_tv_series():
    client = FakeClient(everything=[media(1, 110, fmt="OVA", title="Show"), media(2, 12, title="Show New Thesis")])
    assert resolve(client, FileInfo("Show", 1)).anime_id == 1


def test_resolve_season_one_in_the_name_goes_back_to_the_first_season():
    client = FakeClient(
        everything=[media(2, 12, prequel=1, title="Show Two"), media(1, 12, sequel=2, title="Show One")]
    )
    assert resolve(client, FileInfo("Show", 3, season=1)).anime_id == 1


class ArcClient(FakeClient):
    """The title is the arc's own name: counting the chain would land on the third entry, a different arc."""

    def search(self, title, year, formats):
        seasons = [
            media(1, 12, sequel=2),
            media(2, 12, prequel=1, sequel=3),
            media(3, 12, prequel=2, title="Show Three"),
            media(4, 12, prequel=2, title="Show Arc"),
        ]
        return ([], seasons) if title == "Show Arc" else ([], [])


def test_resolve_season_is_the_entry_the_title_names_not_the_third_one_counted():
    assert resolve(ArcClient(), FileInfo("Show Arc", 1, season=3)).anime_id == 4


def test_resolve_entry_with_the_exact_synonym_goes_before_one_that_only_ranks_higher():
    named = media(2, 11, title="Show New World")
    named["synonyms"] = ["Show Season 3"]
    client = FakeClient(everything=[media(1, 13, title="Show Future Part 3"), named])
    assert resolve(client, FileInfo("Show", 1, season=3)).anime_id == 2


def test_resolve_numbering_goes_on_from_the_earlier_entries_of_the_title():
    client = FakeClient(
        everything=[media(1, 8, sequel=2, title="Show Prelude"), media(2, 8, prequel=1, title="Show Frost")]
    )
    assert (info := resolve(client, FileInfo("Show Frost", 10))).anime_id == 2
    assert info.episode == 2
    assert resolve(client, FileInfo("Show Frost", 5)).episode == 5
    with pytest.raises(SkipUpdate):
        resolve(client, FileInfo("Show Frost", 30))


class SubtitleClient(FakeClient):
    """AniList names the show only by its subtitle: the franchise word of the release is no part of it."""

    def search(self, title, year, formats):
        named = media(5, 12, title="3-nen Z-gumi Ginpachi-sensei")
        unrelated = media(6, 12, title="3-nen Z-gumi Ginpachi-sensei Plus")
        named["synonyms"] = ["Show: Zany Class"]
        return ([], [unrelated, named]) if title == "3 nen Z gumi Ginpachi sensei" else ([], [])


def test_resolve_title_without_its_first_words_is_searched_when_the_whole_finds_nothing():
    assert resolve(SubtitleClient(), FileInfo("Show 3 nen Z gumi Ginpachi sensei", 2)).anime_id == 5
    ova = FileInfo("Show 3 nen Z gumi Ginpachi sensei", 2, media_format="OVA")
    assert resolve(SubtitleClient(), ova).anime_id == 5
    with pytest.raises(SkipUpdate):
        resolve(SubtitleClient(), FileInfo("Other 3 nen Z gumi Ginpachi sensei", 2))
    with pytest.raises(SkipUpdate):  # too short to be more than a coincidence
        resolve(
            ByTitleClient({"of the Ring": [media(1, 12, title="Show: of the Ring")]}),
            FileInfo("Show of the Ring", 2),
        )


def test_resolve_honorific_glued_to_its_name_is_searched_apart_when_the_whole_finds_nothing():
    client = ByTitleClient({"Show Oji san": [media(7, 13, title="Show Oji-san")]})
    assert resolve(client, FileInfo("Show Ojisan", 3)).anime_id == 7


def test_resolve_folder_season_without_such_season_uses_the_show_as_a_whole():
    """ "Rurouni Kenshin (1996) S02/… - 28 - S02E01": AniList has the 94 episodes in one entry."""
    info = resolve(FakeClient(everything=[media(45, 94)]), FileInfo("Show", 28, season=2, folder_season=True))
    assert (info.anime_id, info.episode) == (45, 28)


def _years(*starts):
    """Seasons of "Show" that began in the given years, newest first as AniList may rank them."""
    seasons = [
        media(i + 1, 12, prequel=i or None, sequel=i + 2 if i + 1 < len(starts) else None, start=year)
        for i, year in enumerate(starts)
    ]
    return list(reversed(seasons))


def test_resolve_year_that_a_later_season_began_in_names_that_season():
    """ "One Punch Man (2025) - 05" is season 3, which began in 2025."""
    client = FakeClient(everything=_years(2015, 2019, 2025))
    assert resolve(client, FileInfo("Show", 5, year=2025)).anime_id == 3
    assert resolve(client, FileInfo("Show", 5)).anime_id == 1


def test_resolve_year_does_not_pin_what_it_cannot_tell_apart():
    # two seasons in one year, a year that is the first season's, and an episode the season cannot hold
    assert resolve(FakeClient(everything=_years(2025, 2025)), FileInfo("Show", 5, year=2025)).anime_id == 1
    assert resolve(FakeClient(everything=_years(2015, 2019, 2025)), FileInfo("Show", 5, year=2015)).anime_id == 1
    assert resolve(FakeClient(everything=_years(2015, 2019, 2025)), FileInfo("Show", 30, year=2025)).anime_id == 3


class SpellingClient(FakeClient):
    """AniList spells "JoJo's Bizarre Adventure", which releases write without the apostrophe."""

    def search(self, title, year, formats):
        names = {"JoJo's Bizarre Adventure": 4}
        return ([], [media(names[title], 12, title=title)]) if title in names else ([], [])


def test_resolve_the_spelling_anilist_uses_is_tried_when_the_title_finds_nothing():
    assert resolve(SpellingClient(), FileInfo("JoJos Bizarre Adventure", 1)).anime_id == 4
    with pytest.raises(SkipUpdate, match="Couldn't find"):
        resolve(SpellingClient(), FileInfo("MS Gundam Wing", 1))


def test_resolve_the_respelled_title_keeps_its_season():
    class Seasons(FakeClient):
        def search(self, title, year, formats):
            if not title.startswith("JoJo's Bizarre Adventure"):
                return [], []
            first = media(1, 12, sequel=2, title="JoJo's Bizarre Adventure")
            second = media(2, 12, prequel=1, title="JoJo's Bizarre Adventure 2nd Season")
            return [], [second, first] if "Season 2" in title else [first, second]

    info = resolve(Seasons(), FileInfo("JoJos Bizarre Adventure", 3, season=2))
    assert (info.anime_id, info.episode) == (2, 3)


def test_resolve_spelling_leaves_words_after_the_first_alone():
    """ "The Apothecary Diaries" must never be searched as "The Apothecary Diarie's"."""
    client = RecordingClient()
    with pytest.raises(SkipUpdate):
        resolve(client, FileInfo("The Apothecary Diaries", 1, season=2))
    assert not any("'" in text for text in client.queries)


def test_resolve_spelling_leaves_a_title_with_an_apostrophe_alone():
    client = RecordingClient()
    with pytest.raises(SkipUpdate):
        resolve(client, FileInfo("Dogs of Cat's Eye", 1))
    assert "Dog's of Cat's Eye" not in client.queries


def test_resolve_spelling_is_not_tried_when_the_title_is_found():
    unmarked, marked = "JoJos Bizarre Adventure", "JoJo's Bizarre Adventure"
    client = ByTitleClient({unmarked: [media(9, 12, title=unmarked)], marked: [media(4, 12, title=marked)]})
    assert resolve(client, FileInfo("JoJos Bizarre Adventure", 1)).anime_id == 9


class WordsClient(FakeClient):
    """AniList's English title has more words in between than the file's other name."""

    def search(self, title, year, formats):
        film = media(9, 1, fmt="MOVIE", title="Show Gaiden")
        film["title"]["english"] = "Show: Legend of Raoh: Chapter of Death in Love"
        return ([], [film]) if title == "Legend of Raoh Death in Love" else ([], [])


def test_resolve_other_name_is_found_by_its_words_but_not_a_shorter_one():
    file = FileInfo("Show 1", 1, media_format="MOVIE", alt_title="Legend of Raoh Death in Love")
    assert resolve(WordsClient(), file).anime_id == 9
    with pytest.raises(SkipUpdate):
        resolve(WordsClient(), replace(file, alt_title="Legend of Raoh"))


class ArcFolderClient(FakeClient):
    """The folder names the arc; AniList splits it into two entries and the file numbers straight through."""

    def search(self, title, year, formats):
        if title == "Show Stardust":
            return [], [
                media(1, 24, sequel=2, title="Show: Stardust"),
                media(2, 24, prequel=1, title="Show: Stardust 2"),
            ]
        if title == "Show Missing":
            return [], [media(5, 12, title="Show")]
        return [], []


def test_resolve_arc_of_the_season_folder_is_searched_and_its_numbering_goes_on():
    assert (info := resolve(ArcFolderClient(), FileInfo("Show", 37, season=2, arc="Stardust"))).anime_id == 2
    assert info.episode == 13
    assert resolve(ArcFolderClient(), FileInfo("Show", 17, season=2, arc="Stardust")).anime_id == 1


def test_resolve_arc_that_no_entry_names_is_no_answer():
    with pytest.raises(SkipUpdate):
        resolve(ArcFolderClient(), FileInfo("Show", 3, season=2, arc="Missing"))


def test_resolve_exclamation_marks_of_the_file_pick_between_entries_that_tie():
    client = FakeClient(
        everything=[media(1, 13, title="Show!"), media(2, 26, title="Show!!"), media(3, 12, title="Show?")]
    )
    assert resolve(client, FileInfo("Show", 1, marks="!!")).anime_id == 2
    assert resolve(client, FileInfo("Show", 1, marks="!")).anime_id == 1
    assert resolve(client, FileInfo("Show", 1)).anime_id == 1
    assert resolve(client, FileInfo("Show", 1, marks="?!")).anime_id == 1


def test_resolve_number_past_the_series_is_the_one_episode_ova_named_after_it():
    extra = media(2, 1, fmt="OVA", title="Show OVA")
    extra["synonyms"] = ["Show Episode 13", "Show Episode 13.5"]
    client = FakeClient(everything=[media(1, 12, sequel=2, title="Show"), extra])
    assert (info := resolve(client, FileInfo("Show", 13))).anime_id == 2
    assert info.episode == 1
    assert resolve(client, FileInfo("Show", 5)).anime_id == 1
    with pytest.raises(SkipUpdate):
        resolve(client, FileInfo("Show", 14))


class FolderTitleClient(FakeClient):
    """AniList calls the season by its stage name, which only the folder gives."""

    def search(self, title, year, formats):
        stage = media(5, 14, prequel=4, title="Show Fifth Stage")
        return (
            ([], [media(4, 24, sequel=5, title="Show Fourth Stage"), stage])
            if title == "Show Fifth Stage"
            else ([], [])
        )


def test_resolve_folder_title_that_goes_on_from_the_file_title_is_searched_when_the_whole_finds_nothing():
    file = FileInfo("Show", 7, season=5, folder_title="Show Fifth Stage")
    assert (info := resolve(FolderTitleClient(), file)).anime_id == 5
    assert info.episode == 7
    with pytest.raises(SkipUpdate):
        resolve(FolderTitleClient(), FileInfo("Show", 7, season=5))


class TimesClient(FakeClient):
    """AniList writes the sequel mark with a times sign, which a search for "X2" doesn't find but for a one-off."""

    def search(self, title, year, formats):
        if title == "Show X2 Ketsu":
            return [], [media(9, 1, fmt="OVA", title="Show Ketsu: Extra")]
        return (
            ([], [media(8, 12, title=f"Show{TIMES_SIGN}2 Ketsu")])
            if title == f"Show {TIMES_SIGN}2 Ketsu"
            else ([], [])
        )


def test_resolve_x2_of_the_name_is_searched_as_the_times_sign_when_the_first_search_fits_nothing():
    assert resolve(TimesClient(), FileInfo("Show X2 Ketsu", 3)).anime_id == 8
    assert resolve(TimesClient(), FileInfo("Show X2 Ketsu", 1, media_format="OVA")).anime_id == 9
    with pytest.raises(SkipUpdate):
        resolve(TimesClient(), FileInfo("Show Max Ketsu", 3))


def test_resolve_walk_back_to_the_first_season_keeps_the_exclamation_marks_of_the_file():
    sequel = media(2, 26, prequel=1, title="Show!!")
    client = FakeClient(everything=[sequel, media(1, 13, sequel=2, title="Show!")])
    assert resolve(client, FileInfo("Show", 1, marks="!!")).anime_id == 2
    assert resolve(client, FileInfo("Show", 1)).anime_id == 1
    both = FakeClient(
        everything=[media(2, 12, prequel=1, title="Show Two!"), media(1, 12, sequel=2, title="Show!")]
    )
    assert resolve(both, FileInfo("Show", 1, marks="!")).anime_id == 1


def test_resolve_title_with_the_files_year_is_not_walked_back_to_the_first_season():
    seasons = [media(1, 12, sequel=2, title="Show"), media(2, 12, prequel=1, title="Show (2018)")]
    assert resolve(FakeClient(everything=[seasons[1], seasons[0]]), FileInfo("Show", 7, year=2018)).anime_id == 2
    assert resolve(FakeClient(everything=[seasons[1], seasons[0]]), FileInfo("Show", 7)).anime_id == 1


def test_resolve_title_with_year_and_later_season_targets_the_later_season():
    # E.g. Ranma 1/2 (2024) Season 2 should not be hijacked by the dated Season 1 entry
    seasons = [
        media(1, 12, sequel=2, title="Show (2024)"),
        media(2, 12, prequel=1, title="Show Season 2"),
    ]
    client = FakeClient(everything=seasons)
    assert resolve(client, FileInfo("Show", 6, season=2, year=2024)).anime_id == 2


def test_resolve_season_resolves_when_entry_title_has_roman_numeral():
    entry = media(2, 12, title="Other")
    entry["synonyms"] = ["Show II"]
    client = ByTitleClient({"Show II": [entry]})
    assert resolve(client, FileInfo("Show", 3, season=2)).anime_id == 2


def test_remake_year_can_precede_the_named_seasons_air_date():
    class RemakeClient(FakeClient):
        def search(self, title, year, formats):
            if year or title != "Show Season 3":
                return [], []
            return [], [
                media(1, 24, title="Show"),
                media(2, 24, title="Show Season 3", start=1989),
                media(3, 12, title="Show Season 3", start=2026),
            ]

    assert resolve(RemakeClient(), parse_path("Show (2024) 3rd Season - 11.mkv")).anime_id == 3


def test_shared_season_alias_only_one_arc_has_the_episode():
    short = media(1, 6, title="Bridge Arc")
    long = media(2, 12, title="Next Arc")
    short["synonyms"] = long["synonyms"] = ["Show Season 3"]
    client = FakeClient(everything=[short, long])
    assert resolve(client, FileInfo("Show", 12, season=3)).anime_id == 2
    assert resolve(client, FileInfo("Show", 4, season=3)).anime_id == 1


@pytest.mark.parametrize(("season", "alias"), [(2, "Show 2nd Season"), (3, "Show S3"), (4, "Show 4th Season")])
def test_explicit_season_alias_without_prequel_links(season, alias):
    class AliasClient(FakeClient):
        def search(self, title, year, formats):
            if title == "Show":
                first = media(1, 12, title="Show")
                first["synonyms"] = [f"Show S{season}"]
                return [], [first]
            entry = media(2, 12, title="Other Name")
            entry["synonyms"] = [alias]
            return ([], [entry]) if title == alias else ([], [])

    assert resolve(AliasClient(), FileInfo("Show", 3, season=season)).anime_id == 2


class FolderSeasonClient(FakeClient):
    """Show has 12 + 13 episodes; the season title finds only the second."""

    def search(self, title, year, formats):
        seasons = [media(1, 12, sequel=2, title="Show"), media(2, 13, prequel=1, title="Show 2nd Season")]
        return ([], [seasons[1]]) if title == "Show Season 2" else ([], seasons)


@pytest.mark.parametrize(("episode", "relative"), [(5, 5), (13, 1), (25, 13)])
def test_resolve_folder_season_numbers_are_absolute_when_they_land_past_the_first_season(episode, relative):
    info = resolve(FolderSeasonClient(), FileInfo("Show", episode, season=2, folder_season=True))
    assert (info.anime_id, info.episode) == (2, relative)


@pytest.mark.parametrize(("episode", "relative"), [(5, 5), (13, 13), (25, 13)])
def test_resolve_untitled_file_in_a_season_folder_is_numbered_within_it(episode, relative):
    file = FileInfo("Show", episode, season=2, folder_season=True, untitled=True)
    info = resolve(FolderSeasonClient(), file)
    assert (info.anime_id, info.episode) == (2, relative)


def test_resolve_untitled_episode_in_a_part_folder_is_not_counted_from_the_first_part():
    """ "86 Part 2/E12 - Welcome": 11 + 12 episodes, so E12 counted from Part 1 would be Part 2 E1."""

    class PartClient(FakeClient):
        def search(self, title, year, formats):
            parts = [media(1, 11, sequel=2, title="86"), media(2, 12, prequel=1, title="86 Part 2")]
            return ([], [parts[1]]) if title == "86 Part 2" else ([], parts)

    info = resolve(PartClient(), parse_path("Anime/86 Part 2/E12 - Welcome [F1119374].mkv"))
    assert (info.anime_id, info.episode) == (2, 12)


def test_resolve_numbered_films_ranked_last_first_pick_the_film_by_number():
    films = [
        media(3, 1, fmt="MOVIE", prequel=2, title="Show III"),
        media(1, 1, fmt="MOVIE", sequel=2, title="Show I"),
        media(2, 1, fmt="MOVIE", sequel=3, prequel=1, title="Show II"),
    ]
    assert [resolve(FakeClient(everything=films), FileInfo("Show", n)).anime_id for n in (1, 2, 3)] == [1, 2, 3]
    with pytest.raises(SkipUpdate):
        resolve(FakeClient(everything=films), FileInfo("Show", 4))


def test_resolve_film_named_by_the_file_is_not_counted_from_the_first_film():
    films = [
        media(1, 1, fmt="MOVIE", sequel=2, title="Show I"),
        media(2, 1, fmt="MOVIE", sequel=3, prequel=1, title="Show II"),
        media(3, 1, fmt="MOVIE", prequel=2, title="Show III"),
    ]
    assert [
        resolve(FakeClient(everything=films), FileInfo(f"Show {n}", 1)).anime_id for n in ("I", "II", "III")
    ] == [
        1,
        2,
        3,
    ]


def test_resolve_season_numbering_does_not_go_on_into_a_differently_named_entry():
    seasons = [media(1, 12, sequel=2, title="Owari"), media(2, 4, prequel=1, title="Tsuki")]
    with pytest.raises(SkipUpdate):
        resolve(FakeClient(everything=seasons), FileInfo("Owari", 13, season=1))


def test_resolve_bracketed_name_picks_the_entry_titled_with_it():
    series = media(1, 26, title="Monogatari Second Season")
    series["synonyms"] = ["Nekomonogatari White"]
    black = media(2, 4, title="Nekomonogatari (Kuro)")
    black["title"]["english"] = "Nekomonogatari Black"
    info = resolve(FakeClient(everything=[series, black]), FileInfo("Nekomonogatari", 4, alt_title="Black"))
    assert info.anime_id == 2


BIG_SHOW = ByTitleClient({"Big Show": [media(1, 25, title="Big Show")]})


def test_resolve_numbered_film_is_not_found_by_cutting_its_title_down_to_the_series():
    assert resolve(BIG_SHOW, FileInfo("Big Show Extra Story Chronicle", 1)).anime_id == 1
    with pytest.raises(SkipUpdate):
        resolve(BIG_SHOW, FileInfo("Big Show Movie 04 Chronicle", 1))


def test_resolve_extra_in_a_season_folder_is_not_counted_from_the_first_season():
    file = FileInfo("Show", 2, season=6, media_format="OVA", folder_season=True)
    with pytest.raises(SkipUpdate):
        resolve(ByTitleClient({"Show": [media(5, 1, fmt="OVA", title="Show")]}), file)


def test_resolve_bracketed_word_the_entry_lacks_is_dropped_when_the_whole_finds_nothing():
    file = FileInfo("Nekomonogatari Shiro", 5, alt_title="Shiro")
    assert resolve(ByTitleClient({"Nekomonogatari": [media(1, 26, title="Nekomonogatari")]}), file).anime_id == 1


def test_resolve_part_of_a_short_ova_is_its_episode():
    ova = media(1, 2, fmt="OVA", title="Show Side Story")
    client = FakeClient(everything=[ova])
    assert [resolve(client, FileInfo("Show Side Story", 1, part=n)).episode for n in (1, 2)] == [1, 2]
    named = media(2, 2, fmt="OVA", title="Show Side Story Part 2")
    assert resolve(FakeClient(everything=[named]), FileInfo("Show Side Story", 1, part=2)).episode == 1


def test_resolve_file_beyond_its_season_folder_is_not_cut_down_to_the_series():
    file = FileInfo("Big Show Finale 1", 1)
    assert resolve(BIG_SHOW, file).anime_id == 1
    with pytest.raises(SkipUpdate):
        resolve(BIG_SHOW, replace(file, unused_season=True))


def test_resolve_title_spelled_almost_like_anilists_goes_before_one_sharing_its_first_words():
    series = media(1, 62, title=f"HUNTER{TIMES_SIGN}HUNTER")
    ova = media(2, 14, fmt="OVA", title=f"HUNTER{TIMES_SIGN}HUNTER: Greed Island Final")
    client = ByTitleClient(
        {"Hunter x Hunter": [series], "Greed Island Final": [ova], ova["title"]["romaji"]: [ova]}
    )
    info = resolve(client, FileInfo("Hunter x Hunter Greed Island Final", 11))
    assert (info.anime_id, info.episode, info.guessed_name) == (2, 11, "Hunter x Hunter Greed Island Final")


def test_resolve_title_spelled_almost_like_anilists_keeps_its_season():
    first = media(1, 12, sequel=2, title="Hell Mode: Yarikomi-zuki no Gamer")
    second = media(2, 13, prequel=1, title="Hell Mode: Yarikomi-zuki no Gamer 2nd Season")
    client = ByTitleClient({"Hell Mode": [first, second], first["title"]["romaji"]: [first, second]})
    info = resolve(client, FileInfo("Hell Mode Yarikomizuki no Gamer", 10, season=2))
    assert (info.anime_id, info.episode) == (2, 10)


def test_resolve_closest_title_must_have_the_same_numbers():
    film = media(1, 1, fmt="MOVIE", title="Sample Show Movie 3")
    client = ByTitleClient({"Sample Show Movie": [film], "Sample Show Movie 3": [film]})
    with pytest.raises(SkipUpdate):
        resolve(client, FileInfo("Sample Show Movie 2", 1, unnumbered=True))


def test_resolve_number_ending_the_title_of_a_file_without_one_is_its_episode():
    ova = media(1, 4, fmt="OVA", title="King of Fighters: Another Day")
    client = ByTitleClient({"The King of Fighters Another Day": [ova], ova["title"]["romaji"]: [ova]})
    info = resolve(client, FileInfo("The King of Fighters Another Day 3", 1, unnumbered=True))
    assert (info.anime_id, info.episode) == (1, 3)


def _films():
    return [
        media(1, 1, fmt="MOVIE", sequel=2, title="Show the Movie: #1 Spring"),
        media(2, 1, fmt="MOVIE", sequel=3, prequel=1, title="Show the Movie: #2 Summer"),
        media(3, 1, fmt="MOVIE", prequel=2, title="Show the Movie: #3 Fall"),
    ]


def test_resolve_film_number_counts_the_films_whichever_the_search_ranks_first():
    one, two, three = _films()
    numbered = FileInfo("Show", 2, media_format="MOVIE")
    assert resolve(FakeClient(everything=[three, one, two]), numbered).anime_id == 2
    assert resolve(FakeClient(everything=[one, two, three]), replace(numbered, episode=3)).anime_id == 3


def test_resolve_file_without_a_number_is_not_the_first_film_of_the_series():
    one, two, three = _films()
    assert (
        resolve(FakeClient(everything=[three, one, two]), FileInfo("Show Fall", 1, unnumbered=True)).anime_id == 3
    )


def test_resolve_subtitle_of_a_film_names_its_entry():
    first = media(1, 1, fmt="MOVIE", title="Show: Mezameru Shinpi")
    second = media(2, 1, fmt="MOVIE", title="Show: Tabidachi no Yoake")
    file = FileInfo("Show", 1, media_format="MOVIE", alt_title="Tabidachi no Yoake")
    assert resolve(FakeClient(everything=[first, second]), file).anime_id == 2


def test_resolve_subtitle_of_a_special_is_searched_when_the_shows_results_lack_it():
    other = media(1, 1, fmt="SPECIAL", title="Show: Episode of Merry")
    named = media(2, 1, fmt="SPECIAL", title="SHOW: Episode of Sabo")
    client = ByTitleClient(
        {"Show": [other], "Episode of Sabo": [named, media(3, 1, fmt="SPECIAL", title="Episode of Sabo")]}
    )
    file = FileInfo("Show", 1, media_format="SPECIAL", alt_title="Episode of Sabo", unnumbered=True)
    assert resolve(client, file).anime_id == 2


def test_resolve_numbered_special_is_of_the_entry_that_has_that_many():
    one_off = media(1, 1, fmt="SPECIAL", title="Show: Cold")
    several = media(2, 5, fmt="SPECIAL", title="Show: Extra Lessons")
    info = resolve(FakeClient(everything=[one_off, several]), FileInfo("Show", 4, media_format="SPECIAL"))
    assert (info.anime_id, info.episode) == (2, 4)
    info = resolve(FakeClient(everything=[one_off, several]), FileInfo("Show", 14, media_format="SPECIAL"))
    assert (info.anime_id, info.episode) == (1, 1)


def test_resolve_season_named_by_its_ordinal_needs_no_counting():
    seasons = [
        media(1, 25, sequel=2, title="Show"),
        media(2, 13, sequel=3, prequel=1, title="Show 2nd Season"),
        media(3, 12, sequel=4, prequel=2, title="Show Bloom"),
        media(4, 16, prequel=3, title="Show 3rd Season"),
    ]
    assert resolve(ByTitleClient({"Show": seasons}), FileInfo("Show", 1, season=3)).anime_id == 4


def test_resolve_seasons_are_counted_from_the_first_whichever_the_search_ranks_first():
    first = media(1, 25, sequel=2, title="Show SS")
    second = media(2, 13, sequel=3, prequel=1, title="Show SS+ plus")
    other = media(3, 12, prequel=2, title="Other")
    client = ByTitleClient({"Show SS+": [second, first, other]})
    assert resolve(client, FileInfo("Show SS+", 12, season=2)).anime_id == 2


def test_resolve_year_names_the_entry_that_began_then():
    series = media(1, 8, title="Show (TV)", start=2012)
    series["title"]["english"] = "Show"
    ova = media(2, 1, fmt="OVA", title="Show (OVA)", start=2010)
    client = FakeClient(everything=[series, ova])
    assert resolve(client, FileInfo("Show", 1, year=2010, unnumbered=True)).anime_id == 2
    assert resolve(client, FileInfo("Show", 1, unnumbered=True)).anime_id == 1
    assert resolve(client, FileInfo("Show", 5, year=2010)).anime_id == 1


def test_resolve_episode_beyond_a_one_off_that_only_resembles_the_title_is_of_the_shorter_title():
    special = media(1, 1, fmt="SPECIAL", title="AIR GEAR Special")
    client = ByTitleClient({"Air Gear Trick": [special], "Air Gear": [media(2, 25, title="Air Gear")]})
    info = resolve(client, FileInfo("Air Gear Trick", 12))
    assert (info.anime_id, info.episode) == (2, 12)


def test_resolve_episode_beyond_a_one_off_is_of_the_series_named_like_it():
    special = media(1, 1, fmt="SPECIAL", title="Sora-iro Utility")
    special["title"]["english"] = "Sorairo Utility"
    series = media(2, 12, title="Sora-iro Utility (TV)")
    assert resolve(FakeClient(everything=[special, series]), FileInfo("Sorairo Utility", 4)).anime_id == 2


def test_resolve_file_without_a_number_is_not_searched_by_its_first_words():
    client = ByTitleClient({"Lupin the Third": [media(1, 12, title="Lupin the Third Part 5")]})
    assert resolve(client, FileInfo("Lupin the Third The Blood Spray", 5)).anime_id == 1
    with pytest.raises(SkipUpdate):
        resolve(client, FileInfo("Lupin the Third The Blood Spray", 1, unnumbered=True))


def test_resolve_film_named_like_the_show_goes_before_one_named_more():
    reboot = media(1, 1, fmt="MOVIE", title="Kidou Keisatsu Show REBOOT")
    film = media(2, 1, fmt="MOVIE", title="Kidou Keisatsu Show the Movie")
    file = FileInfo("Kidou Keisatsu Show", 1, media_format="MOVIE", unnumbered=True)
    assert resolve(FakeClient(everything=[reboot, film]), file).anime_id == 2


def test_resolve_film_with_a_year_is_the_one_released_then():
    films = [
        media(1, 1, fmt="MOVIE", title="SHOW STAMPEDE", start=2019),
        media(2, 1, fmt="MOVIE", title="SHOW THE MOVIE: Dead End no Bouken", start=2003),
    ]
    file = FileInfo("Show", 4, year=2003, media_format="MOVIE")
    assert resolve(FakeClient(everything=films), file).anime_id == 2


def test_resolve_special_is_searched_without_the_word_for_its_format():
    special = media(1, 8, fmt="SPECIAL", title="Kobato. Special: Hajimete no Kobato.")
    client = ByTitleClient({"Kobato": [special]})
    info = resolve(client, FileInfo("Kobato Specials", 2, media_format="SPECIAL"))
    assert (info.anime_id, info.episode) == (1, 2)


def test_resolve_later_series_named_exactly_is_not_every_later_season():
    """ "The Prince of Tennis II" S05 updated its first season, the second series of the show."""
    first = media(1, 178, title="Tennis", sequel=2)
    second = media(2, 13, title="Tennis II", prequel=1, sequel=3)
    third = media(3, 13, title="Tennis World Cup", prequel=2)
    client = UnnamedSeasonsClient(everything=[second, first, third])
    assert resolve(client, FileInfo("Tennis II", 8, season=2)).anime_id == 2
    with pytest.raises(SkipUpdate):
        resolve(client, FileInfo("Tennis II", 8, season=5))


def test_resolve_shorts_of_a_show_are_not_the_show():
    show = media(1, 12, title="Sample Show of Words")
    shorts = media(2, 12, fmt="TV_SHORT", duration=2, title="Sample Show of Words Omake Shorts Theater")
    file = FileInfo("Sample Show of Words Omake Shorts", 2)

    class Client(FakeClient):
        def search(self, title, year, formats):
            return ([], []) if "Omake" in title else (self.user, self.everything)

    assert resolve(Client(user=[show], everything=[show, shorts]), file).anime_id == 2
    with pytest.raises(SkipUpdate):
        resolve(Client(user=[show], everything=[show]), file)


def test_resolve_episode_beyond_a_one_episode_ona_is_of_the_series_named_like_it():
    ona = media(1, 1, fmt="ONA", title="School Days")
    series = media(2, 12, title="School Days (TV)")
    client = FakeClient(everything=[ona, series])
    assert resolve(client, FileInfo("School Days", 8)).anime_id == 2
    assert resolve(client, FileInfo("School Days", 1)).anime_id == 1


def test_resolve_season_of_a_series_that_is_one_entry_is_that_entry():
    pilot = media(1, 1, fmt="ONA", title="Pirates Pilot", sequel=2)
    series = media(2, None, title="Pirates", prequel=1, status="RELEASING")
    client = UnnamedSeasonsClient(everything=[series, pilot])
    info = resolve(client, FileInfo("Pirates", 226, season=7))
    assert (info.anime_id, info.episode) == (2, 226)


def test_resolve_season_of_a_title_spelled_a_little_less_alike():
    """ "Sasaki to P-chan Season 2" is "Sasaki to Pii-chan Season 2" on AniList."""
    first = media(1, 12, title="Sasaki to Pii-chan", sequel=2)
    second = media(2, 12, title="Sasaki to Pii-chan Season 2", prequel=1)

    class Client(FakeClient):
        def search(self, title, year, formats):
            return [], ([] if "P chan" in title or "Pxx chan" in title else self.everything)

    file = FileInfo("Sasaki to P chan", 3, season=2)
    info = resolve(Client(everything=[first, second]), file)
    assert (info.anime_id, info.episode, info.guessed_name) == (2, 3, "Sasaki to P chan Season 2")
    other = media(3, 12, title="Sasaki to Miyano Season 2")
    for everything, unfit in [
        ([first, second], replace(file, season=3)),
        ([first, second], replace(file, episode=13)),
        ([other], file),
        ([second, media(4, 12, title="Sasaki to Pi-chan Season 2")], replace(file, title="Sasaki to Pxx chan")),
    ]:
        with pytest.raises(SkipUpdate):
            resolve(Client(everything=everything), unfit)


@pytest.mark.parametrize(("season", "episode", "found"), [(3, 5, (3, 5)), (4, 13, (4, 13)), (4, 23, (5, 10))])
def test_resolve_second_season_of_an_arc_is_the_next_season(season, episode, found):
    series = [
        media(1, 75, title="Diamond no Ace", sequel=2),
        media(2, 51, title="Diamond no Ace: Second Season", prequel=1, sequel=3),
        media(3, 52, title="Diamond no Ace: act II", prequel=2, sequel=4),
        media(4, 13, title="Diamond no Ace: act II - Second Season", prequel=3, sequel=5),
        media(5, 13, title="Diamond no Ace: act II - Second Season Part 2", prequel=4),
    ]
    info = resolve(UnnamedSeasonsClient(everything=series), FileInfo("Diamond no Ace", episode, season=season))
    assert (info.anime_id, info.episode) == found


def test_resolve_part_of_the_first_season_is_that_part():
    """ "Show S01 Part 2" found the bare "Show" first, and updated part 1."""
    first, second = media(1, 12, title="Show", sequel=2), media(2, 12, title="Show Part 2", prequel=1)
    client = ByTitleClient({"Show": [first, second], "Show Part 2": [second]})
    info = resolve(client, FileInfo("Show", 3, season=1, part=2))
    assert (info.anime_id, info.episode) == (2, 3)


def test_resolve_numbering_does_not_go_on_into_a_sequel_that_is_not_out():
    announced = media(2, None, title="Show 2nd Season", prequel=1, status="NOT_YET_RELEASED")
    first = media(1, 12, title="Show", sequel=2)

    class Client(FakeClient):
        def related(self, ids):
            return {2: announced} if 2 in ids else {}

    with pytest.raises(SkipUpdate):
        resolve(Client(everything=[first]), FileInfo("Show", 13))
    extra = media(3, 1, fmt="OVA", title="Show Episode 13")
    assert resolve(Client(everything=[first, extra]), FileInfo("Show", 13)).anime_id == 3


def test_resolve_episode_past_a_title_anilist_spells_with_an_x_is_not_found():
    """The times sign and the "x" were tried in turn, forever."""
    entry = media(1, 12, title="Sample x2 Show")
    client = ByTitleClient({"Sample x2 Show": [entry], "Sample": [entry], "Sample Show": [entry]})
    client.found |= {f"Sample {TIMES_SIGN}2": [entry]}
    with pytest.raises(SkipUpdate):
        resolve(client, FileInfo("Sample x2 Show", 13))


def split_season(second="Show Part 2"):
    return FakeClient(
        everything=[
            media(3, 12, title="Show Season 2", prequel=2, sequel=4),
            media(1, 12, title="Show", sequel=2),
            media(2, 13, title=second, prequel=1, sequel=3),
            media(4, 12, title="Show Season 2 Part 2", prequel=3),
        ]
    )


@pytest.mark.parametrize("name", ["Sho\u00d7w Part 2", "Sho\u00d7w Cour 2"])
@pytest.mark.parametrize(("season", "episode", "found"), [(None, 3, (2, 3)), (1, 3, (2, 3)), (1, 14, (2, 2))])
def test_resolve_part_the_search_misses_is_found_by_the_sequels(name, season, episode, found):
    """ "Spy x Family Part 2" is written with a times sign, so only "Spy x Family" found something: part 1."""
    everything = split_season(name).everything
    client = ByTitleClient({"Show": [everything[1], everything[0], everything[2]]})
    info = resolve(client, FileInfo("Show", episode, season=season, part=2))
    assert (info.anime_id, info.episode) == found


def test_resolve_part_of_a_later_season_is_followed_from_that_season():
    everything = split_season().everything
    everything[3]["title"]["romaji"] = "Sho\u00d7w Season 2 Part 2"
    client = ByTitleClient({"Show Season 2": [everything[0], everything[3]], "Show": everything})
    assert resolve(client, FileInfo("Show", 3, season=2, part=2)).anime_id == 4


def test_resolve_part_no_sequel_is_named_for_stays_with_the_entry_found():
    client = ByTitleClient({"Show": split_season("Show: The Other Arc").everything[1:3]})
    assert resolve(client, FileInfo("Show", 3, part=2)).anime_id == 1


def test_resolve_part_of_a_show_goes_before_that_part_of_its_shorts():
    """ "Re Zero Season 2 Part 2" updated the "Break Time" shorts."""
    shorts = media(1, 12, fmt="ONA", duration=3, title="Re:Zero Break Time 2nd Season Part 2")
    show = media(2, 12, title="Re:Zero Isekai 2nd Season Part 2")
    client = FakeClient(everything=[shorts, show])
    assert resolve(client, FileInfo("Re Zero", 3, season=2, part=2)).anime_id == 2
    client = ByTitleClient({"Re Zero Break Time Season 2 Part 2": [shorts]})
    assert resolve(client, FileInfo("Re Zero Break Time", 3, season=2, part=2)).anime_id == 1


@pytest.mark.parametrize(
    ("season", "part", "episode", "found"),
    [
        (3, 1, 3, (3, 3)),
        (3, 2, 3, (4, 3)),
        (3, 2, 15, (4, 3)),
        (3, 3, 3, (3, 3)),
        (2, 2, 3, (2, 3)),
        (4, 2, 3, (5, 3)),
    ],
)
def test_resolve_part_of_a_season_anilist_does_not_number_is_counted(season, part, episode, found):
    """ "Food Wars S03 Part 2" updated the first season."""
    plates = [
        media(1, 24, title="Food Wars", sequel=2),
        media(2, 13, title="Food Wars Second Plate", prequel=1, sequel=3),
        media(3, 12, title="Food Wars Third Plate", prequel=2, sequel=4),
        media(4, 12, title="Food Wars Third Plate - Train Arc", prequel=3, sequel=5),
        media(5, 12, title="Food Wars Fourth Plate", prequel=4),
    ]
    client = ByTitleClient({"Food Wars": plates})
    file = FileInfo("Food Wars", episode, season=season, part=part)
    info = resolve(client, file)
    assert (info.anime_id, info.episode, info.guessed_name) == (*found, file.query)
    with pytest.raises(SkipUpdate):
        resolve(client, FileInfo("Food Wars", episode, season=6, part=part))


@pytest.mark.parametrize(("season", "found"), [(2, 3), (3, 5)])
def test_resolve_part_of_another_season_is_not_the_part(season, found):
    """ "JoJo S02 Part 2" updated "Stone Ocean Part 2", of the fifth season."""
    series = [
        media(1, 26, title="JoJo", sequel=2),
        media(2, 24, title="JoJo: Crusaders", prequel=1, sequel=3),
        media(3, 24, title="JoJo: Crusaders - Egypt", prequel=2, sequel=4),
        media(4, 12, title="JoJo: Ocean", prequel=3, sequel=5),
        media(5, 12, title="JoJo: Ocean Part 2", prequel=4),
    ]
    series[4]["synonyms"] = ["JoJo Part 2: Ocean"]
    client = ByTitleClient({"JoJo": series, "JoJo Part 2": series[4:]})
    client.related = lambda ids: {m["id"]: m for m in series if m["id"] in ids}
    assert resolve(client, FileInfo("JoJo", 3, season=season, part=2)).anime_id == found


def alternative(entry, other):
    entry["relations"]["edges"].append({"relationType": "ALTERNATIVE", "node": {"id": other, "format": "TV"}})
    return entry


class LinkedClient(ByTitleClient):
    """Also loads entries by ID, as AniList does."""

    def related(self, ids):
        every = {m["id"]: m for pool in self.found.values() for m in pool}
        return {i: every[i] for i in ids if i in every}


@pytest.mark.parametrize(
    ("file", "expected"),
    [
        (FileInfo("Show", 5), (2, 5)),
        (FileInfo("Show", 5, season=1), (2, 5)),
        (FileInfo("Show", 5, year=1999), (1, 5)),
        (FileInfo("Show", 50), (1, 50)),  # too many for the new one
    ],
)
def test_resolve_picks_the_newest_series_of_the_same_title(file, expected):
    old = alternative(media(1, 62, title="Show", start=1999), 2)
    new = alternative(media(2, 24, title="Show (2011)", start=2011), 1)
    info = resolve(LinkedClient({"Show": [old, new]}), file)
    assert (info.anime_id, info.episode) == expected


def test_resolve_keeps_the_old_series_next_to_a_remake_with_a_subtitle_or_when_watching_it():
    old = alternative(media(1, 26, title="Show", start=1998), 2)
    stampede = media(2, 12, title="Show Stampede", start=2023)
    assert resolve(LinkedClient({"Show": [old, stampede]}), FileInfo("Show", 5)).anime_id == 1
    watching = {**old, "mediaListEntry": {"status": "CURRENT", "progress": 4}}
    remake = media(2, 12, title="Show", start=2023)
    assert resolve(LinkedClient({"Show": [watching, remake]}), FileInfo("Show", 5)).anime_id == 1


@pytest.mark.parametrize(
    ("old", "old_season_2", "new", "episode", "expected"),
    [
        (None, None, None, 5, 3),
        ("COMPLETED", ("CURRENT", 4), None, 23, 2),  # goes on into the old second season
        (("CURRENT", 4), None, ("CURRENT", 4), 5, 3),
        (("REPEATING", 4), None, ("COMPLETED", 24), 5, 1),
        (("PAUSED", 4), None, None, 5, 1),
        (("PAUSED", 4), None, None, 9, 3),  # not the next episode of the old one
        (("PLANNING", 0), None, None, 1, 3),
        (("DROPPED", 4), None, None, 5, 3),
    ],
)
def test_resolve_edition_the_user_follows_goes_before_the_newest(old, old_season_2, new, episode, expected):
    def listed(entry, state):
        status, progress = (state, entry["episodes"]) if isinstance(state, str) else state or (None, 0)
        return {**entry, "mediaListEntry": {"status": status, "progress": progress} if status else None}

    entries = [
        listed(alternative(media(1, 18, title="Show", start=1989, sequel=2), 3), old),
        listed(media(2, 143, title="Show: Battle", start=1989, prequel=1), old_season_2),
        listed(alternative(media(3, 24, title="Show (2024)", start=2024), 1), new),
    ]
    for order in (entries, entries[::-1]):
        assert resolve(LinkedClient({"Show": order}), FileInfo("Show", episode)).anime_id == expected


@pytest.mark.parametrize(
    ("title", "synonyms", "expected"),
    [
        ("Show: Merchant", ["Show (2024)"], 2),
        ("Show: Brotherhood", [], 1),
        ("Other Name", ["Show (2024)"], 1),
    ],
)
def test_resolve_edition_with_a_subtitle_counts_only_when_it_is_also_named_by_its_year(title, synonyms, expected):
    old = alternative(media(1, 13, title="Show", start=2008), 2)
    new = {**alternative(media(2, 25, title=title, start=2024), 1), "synonyms": synonyms}
    assert resolve(LinkedClient({"Show": [old, new]}), FileInfo("Show", 5)).anime_id == expected


def test_resolve_prefers_the_series_whose_title_starts_so_over_a_short_with_that_synonym():
    short = {**media(1, 13, fmt="TV_SHORT", duration=4, title="Onigiri"), "synonyms": ["Demon Slayer"]}
    series = media(2, 26, title="Demon Slayer: Kimetsu no Yaiba")
    assert resolve(LinkedClient({"Demon Slayer": [short, series]}), FileInfo("Demon Slayer", 5)).anime_id == 2


def test_resolve_counts_two_entries_with_the_same_season_name_as_one_season():
    names = [None, "KnY 2", "KnY 2", "KnY 3", "KnY 4"]
    arcs = ["Train", "District", "Village", "Training"]
    chain = [media(1, 26, title="Show", sequel=2)]
    chain += [media(i, 11, title=f"Show: {a}", prequel=i - 1, sequel=i + 1) for i, a in enumerate(arcs, 2)]
    chain = [{**m, "synonyms": [n] if n else []} for m, n in zip(chain, names, strict=True)]
    client = LinkedClient({"Show": chain})
    found = [resolve(client, FileInfo("Show", 5, season=n)).anime_id for n in (2, 3, 4)]
    assert found == [2, 4, 5]


def test_resolve_final_specials_go_on_from_the_last_season():
    chain = [
        media(1, 12, title="Show", sequel=2),
        {**media(2, 16, title="Show Final", prequel=1, sequel=3), "synonyms": ["Show Season 2"]},
        media(3, 1, fmt="SPECIAL", duration=61, title="Show Final Chapter 1", prequel=2, sequel=4),
        media(4, 1, fmt="SPECIAL", duration=85, title="Show Final Chapter 2", prequel=3),
    ]
    for m in chain:
        for edge in m["relations"]["edges"]:
            edge["node"]["format"] = chain[edge["node"]["id"] - 1]["format"]
    client = LinkedClient({"Show": chain, "Show Season 2": chain[1:2]})
    found = [resolve(client, FileInfo("Show", n, season=2)) for n in (16, 17, 18)]
    assert [(i.anime_id, i.episode) for i in found] == [(2, 16), (3, 1), (4, 1)]


def test_resolve_refuses_a_listed_season_of_a_show_kept_as_one_entry():
    piece = media(1, None, title="Show", status="RELEASING")
    client = LinkedClient({"Show": [piece], "Show Season 21": [piece]})
    with pytest.raises(SkipUpdate):
        resolve(client, FileInfo("Show", 5, season=21))
    assert resolve(client, FileInfo("Show", 896, season=21)).episode == 896
    long = [
        media(1, 220, title="Show", sequel=2),
        media(2, 500, title="Show Next", prequel=1, sequel=3),
        media(3, 293, title="Child: Show Generations", prequel=2),
    ]
    assert resolve(LinkedClient({"Show": long}), FileInfo("Show", 10, season=2)).anime_id == 2
    with pytest.raises(SkipUpdate):
        resolve(LinkedClient({"Show": long}), FileInfo("Show", 10, season=3))
    with pytest.raises(SkipUpdate):
        resolve(LinkedClient({"Show Next": [long[1], long[0]]}), FileInfo("Show Next", 10, season=2))


def test_resolve_part_of_a_one_cour_season_is_the_second_season():
    chain = [media(1, 13, title="Show", sequel=2), media(2, 12, title="Show 2nd Season", prequel=1)]
    assert resolve(LinkedClient({"Show": chain}), FileInfo("Show", 3, part=2)).anime_id == 2


def test_resolve_ova_of_the_first_season_is_the_one_named_like_the_file():
    second = media(2, 10, fmt="OVA", title="Show\N{FULLWIDTH ASTERISK} OVA")
    first = media(1, 8, fmt="OVA", title="Show OVA")
    info = resolve(LinkedClient({"Show": [second, first]}), FileInfo("Show", 1, media_format="OVA"))
    assert info.anime_id == 1


def test_resolve_counts_seasons_by_date_when_the_sequels_fork():
    first = media(1, 24, title="Show", start=2008, sequel=2)
    first["relations"]["edges"].append({"relationType": "SEQUEL", "node": {"id": 3, "format": "TV"}})
    later = [
        media(2, 12, title="Show II", start=2010, prequel=1),
        media(3, 10, title="Show: Circus", start=2014, prequel=1),
        media(4, 11, title="Show: School", start=2024),
    ]
    client = LinkedClient({"Show": [first, *later]})
    assert [resolve(client, FileInfo("Show", 5, season=n)).anime_id for n in (2, 3, 4)] == [2, 3, 4]
    with pytest.raises(SkipUpdate):
        resolve(client, FileInfo("Show", 5, season=5))


def test_resolve_second_season_is_the_prequel_of_the_only_one_named_so():
    third = {**media(3, 16, title="Wo de Qizi", prequel=2), "synonyms": ["My Wife Season 3"]}
    client = LinkedClient({"My Wife": [third], "Wo": [media(2, 12, title="Wo de Qizi: Er")]})
    assert resolve(client, FileInfo("My Wife", 5, season=2)).anime_id == 2


def test_resolve_drops_results_that_have_nothing_of_the_title():
    client = LinkedClient(
        {
            "Tales Season 2": [media(1, 39, title="Saiunkoku Tale 2nd Season")],
            "Tales": [media(2, 26, title="Tales: Second Season")],
            "Eruyase": [media(3, 1, fmt="ONA", title="Yaseruyagi")],
        }
    )
    assert resolve(client, FileInfo("Tales", 5, season=2)).anime_id == 2
    with pytest.raises(SkipUpdate):
        resolve(client, FileInfo("Eruyase", 1))


def test_resolve_ova_numbered_on_from_the_series():
    series, ova = media(1, 13, title="Show"), media(2, 8, fmt="OVA", title="Show OVA")
    client = LinkedClient({"Show": [series, ova]})
    for file in (FileInfo("Show", 14), FileInfo("Show", 14, season=1, media_format="OVA")):
        info = resolve(client, file)
        assert (info.anime_id, info.episode) == (2, 1)


def test_resolve_act_is_an_episode():
    client = LinkedClient({"Mega Show": [media(1, 4, fmt="SPECIAL", title="Mega Show")]})
    info = resolve(client, FileInfo("Mega Show Acte II", 1, unnumbered=True))
    assert (info.anime_id, info.episode) == (1, 2)


def test_resolve_misspelled_title_that_leads_back_to_itself_ends():
    book = media(1, 12, title="Showing Butlers")
    with pytest.raises(SkipUpdate):
        resolve(
            LinkedClient({"Showing Butler": [book], "Showing": [book]}), FileInfo("Showing Butler", 5, season=9)
        )


def test_resolve_season_named_for_two_entries_keeps_the_part_that_goes_on():
    chain = [
        {**media(1, 11, title="Show", sequel=2), "synonyms": ["Zeigen 2"]},
        {**media(2, 13, title="Show II", prequel=1, sequel=3), "synonyms": ["Show Season 2"]},
        media(3, 12, title="Show II Part 2", prequel=2),
    ]
    info = resolve(LinkedClient({"Show": chain}), FileInfo("Show", 15, season=2))
    assert (info.anime_id, info.episode) == (3, 2)


def test_resolve_season_of_a_longer_title_is_not_the_season_of_the_show():
    chain = [
        media(1, 75, title="Ace", sequel=2),
        media(2, 51, title="Ace: Second Season", prequel=1, sequel=3),
        media(3, 52, title="Ace act II", prequel=2, sequel=4),
        media(4, 13, title="Ace act II: Second Season", prequel=3),
    ]
    client = LinkedClient({"Ace": chain, "Ace Season 2": chain[2:]})
    assert resolve(client, FileInfo("Ace", 5, season=2)).anime_id == 2
    major = [media(1, 25, title="Major 2nd Season 2"), media(2, 26, title="Major S2")]
    assert resolve(LinkedClient({"Major Season 2": major}), FileInfo("Major", 5, season=2)).anime_id == 2


def test_resolve_series_titled_exactly_so_is_not_left_for_a_prequel_with_a_subtitle():
    arc = media(1, 13, title="Show: Golden Age", sequel=2)
    series = media(2, 12, title="Show", prequel=1)
    assert resolve(LinkedClient({"Show": [series, arc]}), FileInfo("Show", 5)).anime_id == 2


def test_resolve_ova_named_so_goes_before_another_show_that_is_an_ova():
    other = media(1, 7, title="Show", fmt="OVA")
    ova = media(2, 3, title="Show OVA", fmt="OVA")
    assert resolve(LinkedClient({"Show": [other, ova]}), FileInfo("Show", 2, media_format="OVA")).anime_id == 2


def test_resolve_film_listed_as_an_ona_is_not_the_first_season():
    chain = [
        {**media(1, 26, title="Show", fmt="ONA", sequel=2), "duration": 20},
        {**media(2, 175, title="Show 2", fmt="ONA", prequel=1), "duration": 20},
    ]
    film = {**media(3, 1, title="Show Movie: Blood", fmt="ONA"), "duration": 93}
    info = resolve(LinkedClient({"Show": [*chain, film]}), FileInfo("Show", 100))
    assert (info.anime_id, info.episode) == (2, 74)


def test_resolve_seasons_sharing_only_a_particle_are_two_seasons():
    chain = [
        media(1, 13, title="Grisaia no Kajitsu", sequel=2),
        media(2, 10, title="Grisaia no Rakuen", prequel=1, sequel=3),
        media(3, 13, title="Grisaia: Phantom Trigger", prequel=2),
    ]
    client = LinkedClient({"Grisaia no Kajitsu": chain})
    assert resolve(client, FileInfo("Grisaia no Kajitsu", 5, season=2)).anime_id == 2


@pytest.mark.parametrize(
    ("path", "anime_id"),
    [
        ("Gintama\N{DEGREE SIGN} - 05.mkv", 2),
        ("Gintama' - 05.mkv", 3),
        ("Gintama - 05.mkv", 1),
        ("Gintama Season 3 Part 2 S01E05.mkv", 4),
        ("Gintama.Season.3.Part.2.S01E05.1080p.WEB-DL.H.264-GRP.mkv", 4),
        ("Gintama\N{DEGREE SIGN}/Season 1/05.mkv", 2),
        ("Gintama Season 3 Part 2/Season 1/S01E05.mkv", 4),
    ],
)
def test_resolve_title_spelled_just_like_an_entry_is_that_entry(path, anime_id):
    chain = [
        media(1, 201, title="Gintama", sequel=3),
        media(3, 51, title="Gintama'", prequel=1, sequel=2),
        media(2, 51, title="Gintama\N{DEGREE SIGN}", prequel=3, sequel=4),
        media(4, 12, title="Gintama Season 3 Part 2", prequel=2),
    ]
    assert resolve(FakeClient(chain), parse_path(path)).anime_id == anime_id


@pytest.mark.parametrize("path", ["Show - 05.mkv", "Show (TV) - 05.mkv", "Show S01E05.mkv"])
def test_resolve_episode_is_of_the_series_not_of_the_ova_with_the_bare_title(path):
    results = [media(1, 6, title="Show", fmt="OVA"), media(2, 25, title="Show (TV)")]
    assert resolve(FakeClient(results), parse_path(path)).anime_id == 2


def test_resolve_film_with_a_number_in_its_title():
    film = media(1, 1, title="Digimon Adventure 02: Hurricane", fmt="MOVIE")
    series = media(2, 54, title="Digimon Adventure")
    info = resolve(
        FakeClient(everything=[series, film]), parse_path("Digimon Adventure 02 Hurricane (2000) [BD].mkv")
    )
    assert (info.anime_id, info.episode) == (1, 1)


def test_resolve_film_with_a_part_and_a_subtitle_is_not_that_part_of_the_series():
    film = media(1, 1, title="Show: Part I: Crimson Bow", fmt="MOVIE")
    chain = [media(2, 25, title="Show", sequel=3), media(3, 12, title="Show Season 2", prequel=2)]
    assert (
        resolve(FakeClient(everything=[*chain, film]), parse_path("Show Part I Crimson Bow (2014).mkv")).anime_id
        == 1
    )


def test_resolve_season_counted_among_results_that_do_not_say_which_it_is():
    chain = [
        media(1, 24, title="Durarara!!", sequel=2),
        media(2, 12, title="Durarara!!x2 Shou", prequel=1, sequel=3),
        media(3, 12, title="Durarara!!x2 Ten", prequel=2),
    ]
    client = LinkedClient({"Durarara": chain, "Durarara Season 2": [chain[2], chain[1]]})
    assert resolve(client, FileInfo("Durarara", 3, season=2)).anime_id == 2


def test_resolve_a_few_episodes_between_seasons_are_a_season_unless_the_file_goes_past_them():
    chain = [
        media(1, 24, title="Show", sequel=2),
        media(2, 4, title="Show: Signs", prequel=1, sequel=3),
        media(3, 24, title="Show: Revival", prequel=2, sequel=4),
        media(4, 24, title="Show: Knights", prequel=3, sequel=5),
        media(5, 12, title="Show: Knights 2nd Season", prequel=4),
    ]
    client = LinkedClient({"Show": chain, "Show Season 2": [chain[4]]})
    assert resolve(client, FileInfo("Show", 3, season=2)).anime_id == 2
    assert resolve(client, FileInfo("Show", 10, season=2)).anime_id == 3
