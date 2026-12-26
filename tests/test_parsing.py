import json
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
from pathlib import Path

import pytest

from anilist_updater.errors import ParseError
from anilist_updater.models import FileInfo
from anilist_updater.parsing import parse_path
from anilist_updater.release import parse_release

FIXTURES_DIR = Path(__file__).parent / "fixtures"
FIXTURES = json.loads((FIXTURES_DIR / "filenames.json").read_text(encoding="utf-8"))
# One group per quirk of release names, so a failure names the one that broke
HACKS = [
    pytest.param(path, expected, id=f"{hack.split()[0]}-{i}")
    for hack, cases in json.loads((FIXTURES_DIR / "hacks.json").read_text(encoding="utf-8")).items()
    for i, (path, expected) in enumerate(cases.items())
]


def check(path, expected):
    if expected == "error":
        with pytest.raises(ParseError):
            parse_path(path)
        return
    info = parse_path(path)
    assert [info.title, info.episode, info.season, info.part, info.year, info.media_format] == expected


@pytest.mark.parametrize(("path", "expected"), FIXTURES.items())
def test_parse_path(path, expected):
    check(path, expected)


@pytest.mark.parametrize(("path", "expected"), HACKS)
def test_release_name_quirks(path, expected):
    check(path, expected)


def test_titled_filename_takes_its_season_from_its_folder():
    info = parse_path("Anime/Sample Show Season 3/Sample Show - 38.mkv")
    assert (info.title, info.season, info.folder_season) == ("Sample Show", 3, True)
    assert parse_path("Anime/Show/Season 3/05.mkv").folder_season
    assert not parse_path("Anime/Sample Show/[Foobar] Sample Show S3 - 05.mkv").folder_season


def test_filename_without_a_title_is_untitled():
    assert parse_path("Anime/Sample Show Part 2/E12 - Welcome.mkv").untitled
    assert not parse_path("Anime/Sample Show S2/[Foobar] Sample Show - 13 (1080p).mkv").untitled


def test_indexed_season_folder_in_a_series_pack():
    folder = r"Battle.Through.The.Heavens.Complete.Series+Specials.S01E001-S05E126\11.Season.05"
    info = parse_path(folder + r"\S05E012.[FSP][MxT].mkv")
    assert (info.query, info.episode, info.folder_season) == ("Battle Through The Heavens Season 5", 12, False)
    inherited = parse_path(folder + r"\E12.mkv")
    assert inherited.query == info.query
    assert inherited.folder_season
    assert parse_path(folder + r"\Other Show S02E03.mkv").query == "Other Show Season 2"


@pytest.mark.parametrize(
    ("name", "query", "episode"),
    [
        ("[Group] Ace of Diamond Act II S2 - 19.mkv", "Ace of Diamond Act II Season 2", 19),
        ("MS ZETA Gundam - Ep. 07.mkv", "Mobile Suit ZETA Gundam", 7),
        ("MS Gundam ZZ - Ep. 11.mkv", "Mobile Suit Gundam ZZ", 11),
        ("BanG Dream!梦想妄想世界 BanG Dream!YUME∞MITA - 03.mp4", "BanG Dream YUME∞MITA", 3),
        ("Afro Samurai 05-END (BDRip).mkv", "Afro Samurai", 5),
        ("Show_Episode-178_FSP.mkv", "Show", 178),
        ("Show/Season 1/2 - Welcome.mkv", "Show", 2),
        ("Show 2nd Season: Another Arc - 03.mkv", "Show 2nd Season Another Arc", 3),
        ("Show Season 2.5 - 03.mkv", "Show Season 2 5", 3),
        ("Show - 01 (OP & ED added).mkv", "Show", 1),
        ("Show - 07 [5.1].mkv", "Show", 7),
        ("[Foobar] Show - 05 [1080p][ED075920].mkv", "Show", 5),
    ],
)
def test_release_titles_and_episode_markers(name, query, episode):
    info = parse_path(name)
    assert (info.query, info.episode) == (query, episode)


@pytest.mark.parametrize(
    "clip", ["[05.5]", "Ep 2 PV", "CM Collection", "126 - Eyecatch", "S2 - ED - 1", "S3 - OP"]
)
def test_bonus_clips_do_not_count_as_episodes(clip):
    with pytest.raises(ParseError):
        parse_path(f"Show/Show - {clip} [1080p].mkv")


def test_filename_without_an_episode_is_unnumbered():
    assert parse_path("[Foobar] Sample Show the Movie [BD 1080p].mkv").unnumbered
    assert not parse_path("[Foobar] Sample Show - 01 [BD 1080p].mkv").unnumbered


@pytest.mark.parametrize(
    ("name", "title"),
    [
        ("[Foobar] Sample Show SAC_2045 [BD 1080p].mkv", "Sample Show SAC 2045"),
        ("[Foobar] Sample Show SAC_2045 - Lasting War [69DF4071].mkv", "Sample Show SAC 2045 Lasting War"),
        ("[Foobar] Space Show 2202 [BD 1080p].mkv", "Space Show 2202"),
    ],
)
def test_year_in_the_title_is_not_the_episode(name, title):
    info = parse_path(name)
    assert (info.title, info.unnumbered) == (title, True)


@pytest.mark.parametrize("folder", ["Series", "TV", "Anime", "Episodes", "Video", "Videos"])
def test_generic_folder_is_not_the_title(folder):
    """ "SNAFU S01+OVA …-EMBER/Series/S01E07-…" took "Series" as the show."""
    root = "Yahari Ore no Seishun Love Comedy wa Machigatteiru S01+OVA 1080p Dual Audio BDRip x265-EMBER"
    assert parse_path(f"{root}/{folder}/S01E07-Anyway, Getting No Rest [0CB50FDA].mkv").title == (
        "Yahari Ore no Seishun Love Comedy wa Machigatteiru"
    )
    assert parse_path(f"{folder}/Clannad/Clannad - 03.mkv").title == "Clannad"
    assert parse_path(f"{folder}/S01E13-The Challengers [6DE3F599].mkv").title == folder


def test_numbered_name_is_not_titled_by_a_trailing_group():
    """ "01. Angel Beats! (2010) [BD …][kuchikirukia].mkv" took the uploader's name for the show."""
    info = parse_path("01. Angel Beats! (2010) [BD 1080p Hi10P AAC dual-audio ][kuchikirukia].mkv")
    assert (info.title, info.episode, info.year) == ("Angel Beats", 1, 2010)
    assert parse_path("[Group][Naruto][01][1080p].mkv").title == "Naruto"


def test_n_of_m_is_the_number_without_the_total():
    """ "Movie 01 of 03" became the title "MSG 0079 01 of" with episode 3."""
    info = parse_path("Compilation Movies/MSG 0079 - Movie 01 of 03 - The Movie (1981 - 720p TRI Audio).mkv")
    assert (info.title, info.episode, info.media_format) == ("MSG 0079 01", 1, "MOVIE")
    info = parse_path("Show/Show - Ep. 03 of 12 [1080p].mkv")
    assert (info.title, info.episode) == ("Show", 3)
    assert parse_path("Show/Show - Part 2 of 3 [1080p].mkv").title == "Show"
    info = parse_path("[Group] Fist of the North Star - 05 (BD 1080p).mkv")
    assert (info.title, info.episode) == ("Fist of the North Star", 5)


@pytest.mark.parametrize(
    "path",
    [
        "Show (Dual Audio)/NC/NCED/01 - Wind.mkv",
        "Clannad Collection/CLANNAD D1/BDMV/STREAM/00000.m2ts",
        "Show [BDRip]/BD Menu/[Beatrice-Raws] Show (BD Menu 01) [BDRip 1920x1080 HEVC TrueHD].mkv",
        "Show/CM&PV/[Beatrice-Raws] Show (Long PV) [BDRip 1920x804 HEVC DTSHD].mkv",
        "Show [BD]/SPs/[VCB-Studio] Show [Insert Song Lyric PV][Ma10p_1080p][x265_flac].mkv",
        "Show (BD)/Extras/Eyecatches/Show - Eyecatches [BD-DVDRip 1440x1080 x265 FLAC].mkv",
        "Show/1a. Show (1979-80)/OP and ED/a. Show - OP (Opening-Intro) Video.mkv",
        "Show/1e. SEED Extras/Show Disc 1 - Episode, Chapter and Subtitle Menu (720p).mp4",
    ],
)
def test_bonus_files_are_not_episodes(path):
    with pytest.raises(ParseError, match="extra"):
        parse_path(path)


@pytest.mark.parametrize(
    "folder",
    ["Bonus", "Featurettes", "Trailers", "Scans", "Soundtracks", "CDs", "Menus", "Creditless", "NCOP", "Promos"],
)
def test_bonus_folders_are_not_episodes(folder):
    with pytest.raises(ParseError, match="extra"):
        parse_path(f"Show [BD 1080p]/{folder}/Show - 01 [Ma10p_1080p].mkv")


@pytest.mark.parametrize(
    "word",
    [
        "MV",
        "Trailer",
        "Trailers",
        "Preview",
        "Previews",
        "Announcement",
        "Lyric Video",
        "Animatics",
        "Audio Guide",
    ],
)
def test_bonus_words_in_brackets_are_not_episodes(word):
    for name in (f"[Group] Show [{word}][1080p].mkv", f"[Group] Show ({word}) [1080p].mkv"):
        with pytest.raises(ParseError, match="extra"):
            parse_path(name)


def test_specials_next_to_extras_are_still_episodes():
    assert parse_path("Show [BD]/SPs/[VCB-Studio] Show [SP01][Ma10p_1080p][x265_flac].mkv").episode == 1
    assert parse_path("Show/Specials/Gintama Harumatsuri (2010) [0912D4FC].mkv").title == "Gintama Harumatsuri"


@pytest.mark.parametrize("folder", ["SP", "SPs"])
def test_sp_folders_hold_real_specials(folder):
    info = parse_path(f"Show [BD]/{folder}/[VCB-Studio] Show [SP01][Ma10p_1080p][x265_flac].mkv")
    assert (info.title, info.episode, info.media_format) == ("Show", 1, "SPECIAL")


@pytest.mark.parametrize(
    "path",
    [
        "Clannad S00E02 - Mei Sunohara Another Story (OVA).mkv",
        "Clannad/Clannad S00E02 OVA.mkv",
        "[Group] Clannad - S00E02 (OVA) [BD 1080p].mkv",
    ],
)
def test_season_zero_naming_a_format_is_not_skipped(path):
    info = parse_path(path)
    assert (info.title, info.episode, info.season, info.media_format) == ("Clannad", 2, 0, "OVA")


def test_native_title_gets_the_latin_folder_as_its_other_name():
    assert (
        parse_path("Sample Show/[Foobar] 样本 - 01 (B-Global 1920x1080 HEVC AAC MKV).mkv").folder_title
        == "Sample Show"
    )
    assert parse_path("[Foobar] 样本 - 01 (B-Global 1920x1080 HEVC AAC MKV).mkv").folder_title is None


def test_season_folder_a_file_goes_beyond_is_marked_unused():
    info = parse_path("Anime/Sample Show Season 4/[Foobar] Sample Show - Finale 1.mkv")
    assert (info.title, info.season, info.unused_season) == ("Sample Show Finale 1", None, True)
    assert not parse_path("Anime/Sample Show Season 4/[Foobar] Sample Show - 60.mkv").unused_season
    assert not parse_path("Anime/Other Show S2/[Foobar] Sample Show - 05.mkv").unused_season
    # the first season's series entry is a fair answer for a file that names more than the show
    assert not parse_path("Anime/Sample Show Season 1/[Foobar] Sample Show - Finale 1.mkv").unused_season


def test_windows_separators():
    assert parse_path(r"D:\Anime\86 Eighty-Six\E12 - Welcome [F1119374].mkv").title == "86 Eighty Six"


@pytest.mark.parametrize("episode", range(1, 14))
def test_each_file_of_a_series_gets_its_own_episode(episode):
    name = f"[Foobar] Sample Show S2 - {episode:02}v2 (BD 1080p) [ABCD1234].mkv"
    info = parse_path(name)
    assert (info.title, info.season, info.episode) == ("Sample Show", 2, episode)


def test_alternative_titles_pick_the_latin_one():
    release = parse_release("[Foobar] Sample Show /  样本 - 02 [1080P][CHT][MP4]")
    assert (release.title, release.episode) == ("Sample Show", 2)
    release = parse_release("[Foobar] 样本 第二季 / Sample Show (2026) [01][1080P]")
    assert (release.title, release.season, release.year, release.episode) == ("Sample Show", 2, 2026, 1)


def test_guessit_is_not_imported():
    code = (
        "import sys, anilist_updater.parsing as p; p.parse_path('Show - 01.mkv'); print('guessit' in sys.modules)"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)  # ruff: ignore[subprocess-without-shell-equals-true]
    assert result.stdout.strip() == "False"


def test_release_parts():
    release = parse_release("[Foobar] Sample Show S2 - 02v2 (BD 1080p) [ABCD1234].mkv")
    assert (release.group, release.crc, release.version, release.resolution, release.source, release.tags) == (
        "Foobar",
        "ABCD1234",
        2,
        "1080p",
        "BD",
        (),
    )
    assert parse_release("Sample.Show.S01E01.1080p.WEB-DL.H.264-GRP.mkv").group == "GRP"
    assert parse_release("Sample Show S01E01 1080p WEB-DL Dual-Audio").group is None
    release = parse_release("[Foobar] Sample Show (Other Name) [Dual Audio] - 01 [1080p]")
    assert (release.alt_titles, release.tags) == (("Other Name",), ("Dual Audio",))


def test_decimal_episode_keeps_the_title_clean():
    release = parse_release("Sample Show - 06.5.mkv")
    assert (release.title, release.episode, release.skip) == ("Sample Show", None, "a special between episodes")


def test_leading_number_keeps_the_text_after_it_as_a_last_resort():
    release = parse_release("03 - Sample Show.mkv")
    assert (release.title, release.episode, release.episode_title) == (None, 3, "Sample Show")
    assert parse_release("E12 - Welcome.mkv").episode_title is None


@pytest.mark.parametrize(
    ("path", "absolute"),
    [
        ("[Foobar] Sample Show S2 [02(14)][Ma10p_1080p][x265_flac].mkv", 14),
        ("[Foobar] Sample Show - S02E12 (063).mkv", 63),
        ("[Foobar] Sample Show - S02E12 (1080p).mkv", None),
        ("[Foobar] Sample Show - S02E12 [1080].mkv", None),
        ("[Foobar] Sample Show - 12 (063).mkv", None),
    ],
)
def test_absolute_number_beside_the_episode(path, absolute):
    assert parse_path(path).absolute == absolute


@pytest.mark.parametrize(
    ("path", "title", "alt_title"),
    [
        ("[Foobar] Sample Show (Other Name) - 03 [1080p].mkv", "Sample Show", "Other Name"),
        (
            "[Foobar] Sample Show - Fujiko Mine`s Lie (Mine Fujiko) [BD].mkv",
            "Sample Show Fujiko Mine's Lie",
            "Mine Fujiko",
        ),
        (
            "[Foobar] Sample Studio - Movie 00 - Wind Valley [BD 1080p].mkv",
            "Sample Studio 00 Wind Valley",
            "Wind Valley",
        ),
        ("[Foobar] Sample Show Movie 01 - First Part - Initiation.mkv", None, "First Part Initiation"),
        (
            "[Foobar] Sample Studio - Movie 04 - Kiki's Service [BD 1080p].mkv",
            "Sample Studio 04 Kiki's Service",
            "Kiki's Service",
        ),
        ("Sample Show - Movie 1-The Legend of Raoh (2006) BD 1080p.mkv", None, "The Legend of Raoh"),
        (
            "[Foobar]Sample Show Movie - 01 - Tabidachi no Yoake_-_(BD1080p_x265).mkv",
            "Sample Show",
            "Tabidachi no Yoake",
        ),
        ("[Foobar] Sample Show OVA - Brother, Sister, Lover.mkv", "Sample Show", "Brother Sister Lover"),
        (
            "[Foobar] Sample Show (The Other Name) - OVA (WEB 1080p) [B489060A].mkv",
            "Sample Show",
            "The Other Name",
        ),
        ("[Foobar] Sample Show - 03 [1080p].mkv", "Sample Show", None),
        ("[Erai-raws] Sousou no Frieren - 05 [1080p][Multiple Subtitle][ABCD1234].mkv", "Sousou no Frieren", None),
        ("[Group] Black Clover - 170 (END) [1080p].mkv", "Black Clover", None),
        ("[Group] Show - 05 [Japanese Audio][1080p].mkv", "Show", None),
        ("[Group] Show - 05 [Netflix][1080p].mkv", "Show", None),
    ],
)
def test_other_name_of_the_show(path, title, alt_title):
    info = parse_path(path)
    assert info.alt_title == alt_title
    assert title is None or info.title == title


def test_title_stays_plain_and_the_query_adds_season_and_part():
    info = parse_path("[Foobar] Sample Show S2 Part 2 - 05 [1080p].mkv")
    assert (info.title, info.season, info.part) == ("Sample Show", 2, 2)
    assert info.query == "Sample Show Season 2 Part 2"
    assert FileInfo("Sample Show", 1).query == "Sample Show"
    assert FileInfo("Sample Show", 1, season=1).query == "Sample Show"
    assert FileInfo("Sample Show", 1, season=1, part=2).query == "Sample Show Season 1 Part 2"
    assert FileInfo("Sample Show", 1, part=1).query == "Sample Show Part 1"
    assert FileInfo("Sample Show", 1, season=2, part=1).query == "Sample Show Season 2"
    assert FileInfo("Sample Show", 1, season=1, part=1).query == "Sample Show"


@pytest.mark.parametrize(
    ("path", "arc"),
    [
        ("Show/Season 02 (Part 03) - Stardust Crusaders/Show (2012) S02E37.mkv", "Stardust Crusaders"),
        ("Show/Season 2 - Soul Society Arc/Show - S02E03.mkv", "Soul Society Arc"),
        ("Show/Season 2/Show - S02E03.mkv", None),
        ("Show/Season 3 Roberta's Blood Trail/Show - 026.mkv", "Roberta's Blood Trail"),
        ("Show/Season 3/Show - 026.mkv", None),
    ],
)
def test_arc_named_by_the_season_folder(path, arc):
    assert parse_path(path).arc == arc


@pytest.mark.parametrize(
    ("path", "marks"),
    [
        ("[Foobar] Sample Show!! [01][1080p].mkv", "!!"),
        ("[Foobar] Sample Show! - 03 [1080p].mkv", "!"),
        ("[Foobar] Sample Show - 03 [1080p].mkv", ""),
        ("[Foobar] Sample Show - 03! [1080p].mkv", ""),
    ],
)
def test_marks_the_title_ends_with(path, marks):
    assert parse_path(path).marks == marks


@pytest.mark.parametrize(
    ("path", "folder_title"),
    [
        ("[Foobar] 09 - Sample Show Fifth Stage/[Foobar] Sample Show - S05E07.mkv", "Sample Show Fifth Stage"),
        ("Sample Show Collection/Sample Show - 03.mkv", "Sample Show Collection"),
        ("Sample Show/Sample Show - 03.mkv", None),
        ("Sample Showcase/Sample Show - 03.mkv", None),
        ("Other/Sample Show - 03.mkv", None),
    ],
)
def test_folder_title_that_goes_on_from_the_file_title(path, folder_title):
    assert parse_path(path).folder_title == folder_title


def test_number_followed_by_words_stays_in_the_title_when_a_season_episode_follows():
    release = parse_release("[Foobar] Sample Show - 100 Years Quest - S01E01v2.mkv")
    assert (release.title, release.season, release.episode) == ("Sample Show 100 Years Quest", 1, 1)
    assert parse_release("[Foobar] Sample Show - 100 Years Quest - 05.mkv").episode == 5


@pytest.mark.parametrize(
    ("path", "title", "season", "episode"),
    [
        ("[Erai-raws] Tensei Shitara Ken Deshita II - 03.mkv", "Tensei Shitara Ken Deshita", 2, 3),
        ("[HorribleSubs] Sword Art Online II - 01.mkv", "Sword Art Online", 2, 1),
        ("[Erai-raws] Mushoku Tensei III - 13.mkv", "Mushoku Tensei", 3, 13),
        ("[Erai-raws] Sample Show IV - 02.mkv", "Sample Show", 4, 2),
        ("[SubsPlease] Lupin III - 01.mkv", "Lupin III", None, 1),
    ],
)
def test_roman_numeral_season_parsing(path, title, season, episode):
    info = parse_path(path)
    assert (info.title, info.season, info.episode) == (title, season, episode)


def test_bracket_typo_in_release_group():
    release = parse_release("[Mites[ Clannad - After Story - 05 [1080p].mp4")
    assert (release.group, release.title, release.episode) == ("Mites", "Clannad After Story", 5)


def test_bare_episode_number_before_quoted_episode_title():
    release = parse_release("[FMA1394] Fullmetal Alchemist 18 'Marcoh's Notes' [US BD].mkv")
    assert (release.title, release.episode, release.episode_title) == (
        "Fullmetal Alchemist",
        18,
        "Marcoh's Notes",
    )


@pytest.mark.parametrize(
    ("name", "season", "part"),
    [("Show Part II - 05.mkv", None, 2), ("Jojo Part IV - 05.mkv", None, 4), ("Show Pt. III - 05.mkv", None, 3)],
)
def test_part_roman_numeral_is_not_a_season(name, season, part):
    release = parse_release(f"[Group] {name}")
    assert (release.season, release.part) == (season, part)


@pytest.mark.parametrize(
    "path",
    [
        "Naruto Shippuden - Complete/Naruto - S00E01.mkv",
        "Attack on Titan Final Season/Attack on Titan - S00E01.mkv",
        "Bleach Complete [BD]/Bleach - S00E01.mkv",
    ],
)
def test_special_in_pack_folder_is_not_named_by_it(path):
    with pytest.raises(ParseError):
        parse_path(path)


@pytest.mark.parametrize("text", ["[Gr[oup] Show - 05.mkv", "[Group[Other] Show - 05.mkv"])
def test_bracket_inside_group_is_kept_in_the_group(text):
    assert parse_release(text).title == "Show"


def test_episode_zero_is_skipped():
    with pytest.raises(ParseError):
        parse_path("[Group] Show - 00 [1080p].mkv")


def test_acute_accent_is_an_apostrophe():
    assert parse_release("[Group] Anime\u00b4s Title - 05.mkv").title == "Anime's Title"


def test_season_zero_file_in_a_season_folder_is_skipped():
    """The S00 number is TVDB's order of all specials; "(S01) Free! …/Free! S00E01" matched another season's special."""
    with pytest.raises(ParseError, match="season 0"):
        parse_path("(S01) Free! Iwatobi Swim Club/Free! S00E01-E02 FrFr! 1 Makoto's Problem!.mkv")


@pytest.mark.parametrize(
    ("name", "title", "episode"),
    [
        ("[SubsPlease] EX-ARM - 05 (1080p) [ABCD1234].mkv", "EX ARM", 5),
        ("[HorribleSubs] Special 7 - 05 [1080p].mkv", "Special 7", 5),
        ("[Foobar][Opus COLORs][03][1080p].mkv", "Opus COLORs", 3),
        ("[Foobar][Softsub][Show Name][05].mkv", "Show Name", 5),
    ],
)
def test_titles_that_look_like_a_format_or_a_tag(name, title, episode):
    info = parse_path(name)
    assert (info.title, info.episode, info.media_format) == (title, episode, None)
