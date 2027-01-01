"""Video/subtitle pairing."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from subsyncr.core.matcher import (
    build_subtitle_groups,
    extract_identifier,
    identifier_conflict,
    normalize_name,
    propose_matches,
    rank_subtitles,
)
from subsyncr.core.models import MatchMethod, SyncOptions
from subsyncr.core.nearby import nearby_subtitles
from subsyncr.core.planner import jobs_from_matches
from subsyncr.core.scanner import scan_media, scan_subtitles

# The media_tree fixture also takes a keyword-only `subfolder`.
Tree = Callable[..., Path]


def test_extracts_episode_identifiers() -> None:
    assert extract_identifier("Show.S01E04.1080p") == "s1e4"
    assert extract_identifier("Show.1x04") == "s1e4"
    assert extract_identifier("Show Season 1 Episode 4") == "s1e4"
    assert extract_identifier("Daily.Show.2021.03.09") == "d20210309"
    assert extract_identifier("Just A Movie") is None


def test_normalize_strips_release_noise() -> None:
    assert normalize_name("Show.S01E01.1080p.BluRay.x264-GRP") == "show s01e01 grp"


def test_identifier_match_beats_differing_naming_styles(media_tree: Tree) -> None:
    folder = media_tree(
        [
            "Some.Show.S01E01.1080p.BluRay.x264-GRP.mkv",
            "some show s01e01.en.srt",
        ]
    )
    plan = propose_matches(scan_media(folder), scan_subtitles(folder))
    assert len(plan.matches) == 1
    match = plan.matches[0]
    assert match.method is MatchMethod.IDENTIFIER
    assert match.confidence == 100.0
    assert match.subtitle is not None
    assert match.subtitle.name == "some show s01e01.en.srt"


def test_one_video_claims_every_language_variant(media_tree: Tree) -> None:
    """The gap the proof of concept had: matching was strictly 1:1."""
    folder = media_tree(
        [
            "Show.S01E01.mkv",
            "Show.S01E01.en.srt",
            "Show.S01E01.es.srt",
            "Show.S01E01.en.forced.srt",
        ]
    )
    plan = propose_matches(scan_media(folder), scan_subtitles(folder))
    assert len(plan.matches) == 3
    assert {match.video.name for match in plan.matches} == {"Show.S01E01.mkv"}
    assert {match.language for match in plan.matches} == {
        "en",
        "es",
        "en (forced)",
    }
    assert not plan.unmatched_subtitles


def test_unmatched_video_is_reported_not_dropped(media_tree: Tree) -> None:
    folder = media_tree(["Show.S01E01.mkv", "Show.S01E02.mkv", "Show.S01E01.en.srt"])
    plan = propose_matches(scan_media(folder), scan_subtitles(folder))
    unmatched = [match for match in plan.matches if not match.matched]
    assert len(unmatched) == 1
    assert unmatched[0].video.name == "Show.S01E02.mkv"
    assert unmatched[0].method is MatchMethod.UNMATCHED
    assert unmatched[0].reasons


def test_orphan_subtitles_are_surfaced(media_tree: Tree) -> None:
    folder = media_tree(
        ["Show.S01E01.mkv", "Show.S01E01.en.srt", "Other.S09E09.en.srt"]
    )
    plan = propose_matches(scan_media(folder), scan_subtitles(folder))
    assert [path.name for path in plan.unmatched_subtitles] == ["Other.S09E09.en.srt"]


def test_ambiguous_identifier_is_not_locked(media_tree: Tree) -> None:
    """Two videos claiming s1e1 means the key proves nothing."""
    folder = media_tree(
        [
            "Show.S01E01.PROPER.mkv",
            "Show.S01E01.REPACK.mkv",
            "Show.S01E01.en.srt",
        ]
    )
    plan = propose_matches(scan_media(folder), scan_subtitles(folder))
    locked = [m for m in plan.matches if m.method is MatchMethod.IDENTIFIER]
    assert not locked


def test_previously_synced_output_is_not_offered_as_input(media_tree: Tree) -> None:
    """Re-scanning a folder must not queue our own output for a second pass."""
    folder = media_tree(
        ["Show.S01E01.mkv", "Show.S01E01.en.srt", "Show.S01E01.en.synced.srt"]
    )
    names = {path.name for path in scan_subtitles(folder)}
    assert names == {"Show.S01E01.en.srt"}


def test_a_custom_output_suffix_is_also_skipped_on_rescan(media_tree: Tree) -> None:
    """The suffix is a setting, so the built-in marker alone is not enough.

    Someone who set it to ".fixed" would otherwise see last run's results
    offered back as fresh input on the next scan.
    """
    folder = media_tree(
        ["Show.S01E01.mkv", "Show.S01E01.en.srt", "Show.S01E01.en.fixed.srt"]
    )
    assert {p.name for p in scan_subtitles(folder)} == {
        "Show.S01E01.en.srt",
        "Show.S01E01.en.fixed.srt",
    }
    names = {p.name for p in scan_subtitles(folder, output_suffix=".fixed")}
    assert names == {"Show.S01E01.en.srt"}


def test_fuzzy_match_flags_a_close_runner_up(media_tree: Tree) -> None:
    folder = media_tree(
        [
            "The Big Show 2020.mkv",
            "The Big Show 2020 Part One.srt",
            "The Big Show 2020 Part Two.srt",
        ]
    )
    plan = propose_matches(scan_media(folder), scan_subtitles(folder), threshold=50.0)
    fuzzy = [m for m in plan.matches if m.method is MatchMethod.FUZZY]
    assert fuzzy
    assert any("runner-up" in reason for match in fuzzy for reason in match.reasons)


def test_threshold_rejects_weak_pairings(media_tree: Tree) -> None:
    folder = media_tree(["Completely Different Film.mkv", "Unrelated Show Name.srt"])
    plan = propose_matches(scan_media(folder), scan_subtitles(folder), threshold=99.0)
    assert not plan.matched


def test_conflicting_episodes_are_review_only() -> None:
    video = Path("Long Show_Name_S03E06.Cog.mkv")
    wrong = Path("Long Show_Name_S03E07.Cog [eng].srt")
    plan = propose_matches([video], [wrong])
    (conflict,) = plan.matches
    assert conflict.subtitle == wrong
    assert conflict.method is MatchMethod.CONFLICT
    assert all(key in conflict.reasons[0] for key in ("s3e6", "s3e7"))
    assert not jobs_from_matches(plan.matches, SyncOptions())


def test_conflicting_episode_cannot_outscore_a_compatible_fuzzy_match() -> None:
    video = Path("The Long Show S03E06 Cog.mkv")
    wrong = Path("The Long Show S03E07 Cog [eng].srt")
    compatible = Path("Long Show Cog [eng].srt")
    (match,) = propose_matches([video], [wrong, compatible], threshold=60).matches
    assert match.subtitle == compatible
    assert match.method is MatchMethod.FUZZY


def test_groups_collapse_language_variants(media_tree: Tree) -> None:
    folder = media_tree(["ep.en.srt", "ep.es.srt", "ep.fr.srt", "other.en.srt"])
    groups = build_subtitle_groups(scan_subtitles(folder))
    sizes = sorted(len(group.entries) for group in groups)
    assert sizes == [1, 3]


def test_recursive_scan_finds_nested_files(media_tree: Tree) -> None:
    root = media_tree(["Show.S01E01.mkv"])
    media_tree(["Show.S01E01.en.srt"], subfolder="subs")
    plan = propose_matches(scan_media(root), scan_subtitles(root))
    assert plan.matched


def test_subtitle_references_can_be_scanned(media_tree: Tree) -> None:
    """Aligning against a known-good subtitle needs no ffmpeg at all."""
    from subsyncr.core.scanner import scan_references

    folder = media_tree(["Show.S01E01.mkv", "Show.S01E01.en.srt", "Show.S01E01.es.srt"])
    assert [p.name for p in scan_references(folder)] == ["Show.S01E01.mkv"]
    as_subtitles = scan_references(folder, subtitles_as_reference=True)
    assert {p.name for p in as_subtitles} == {
        "Show.S01E01.en.srt",
        "Show.S01E01.es.srt",
    }


def _pairs(plan) -> set[tuple[str, str]]:
    return {
        (match.video.name, str(Path(match.subtitle.parent.name) / match.subtitle.name))
        for match in plan.matches
        if match.matched and match.subtitle is not None
    }


def test_generic_subtitles_match_by_their_episode_folder(media_tree: Tree) -> None:
    """Season packs keep 2_English.srt in a folder named after each episode."""
    root = media_tree(
        [
            "Show.S01E01.1080p-GRP.mkv",
            "Show.S01E02.1080p-GRP.mkv",
            "Subs/Show.S01E01.1080p-GRP/2_English.srt",
            "Subs/Show.S01E01.1080p-GRP/3_French.srt",
            "Subs/Show.S01E02.1080p-GRP/2_English.srt",
            "Subs/Show.S01E03.1080p-GRP/2_English.srt",
        ]
    )
    plan = propose_matches(scan_media(root), scan_subtitles(root))
    first, second = "Show.S01E01.1080p-GRP", "Show.S01E02.1080p-GRP"
    assert _pairs(plan) == {
        (f"{first}.mkv", str(Path(first) / "2_English.srt")),
        (f"{first}.mkv", str(Path(first) / "3_French.srt")),
        (f"{second}.mkv", str(Path(second) / "2_English.srt")),
    }
    assert {match.method for match in plan.matches} == {MatchMethod.FOLDER}
    # An episode with no video stays visible rather than landing on another.
    assert [path.parent.name for path in plan.unmatched_subtitles] == [
        "Show.S01E03.1080p-GRP"
    ]


def test_generic_subtitles_match_the_only_video_beside_them(media_tree: Tree) -> None:
    root = media_tree(
        [
            "Alpha (2020)/Alpha.mkv",
            "Alpha (2020)/Subs/English.srt",
            "Beta (2021)/Beta.mkv",
            "Beta (2021)/Subs/Spanish.srt",
        ]
    )
    plan = propose_matches(scan_media(root), scan_subtitles(root))
    assert [(m.video.name, m.language) for m in plan.matches] == [
        ("Alpha.mkv", "en"),
        ("Beta.mkv", "es"),
    ]
    assert not plan.unmatched_subtitles


def test_generic_subtitles_are_not_guessed_between_videos(media_tree: Tree) -> None:
    root = media_tree(["Alpha.mkv", "Beta.mkv", "Subs/2_English.srt"])
    plan = propose_matches(scan_media(root), scan_subtitles(root))
    assert not plan.matched
    lone = media_tree(["Alpha.mkv", "Gamma Film/Subs/2_English.srt"], subfolder="other")
    plan = propose_matches(scan_media(lone), scan_subtitles(lone))
    assert not plan.matched


def test_one_episode_takes_languages_from_several_releases() -> None:
    video = Path("Some.Show.S01E01.1080p.BluRay-AAA.mkv")
    english = Path("Some.Show.S01E01.WEB-BBB.en.srt")
    spanish = Path("Some Show 1x01 CCC.es.srt")
    second_english = Path("Some.Show.S01E01.HDTV-DDD.en.srt")
    other_show = Path("Nothing.Alike.S01E01.fr.srt")
    plan = propose_matches([video], [english, spanish, second_english, other_show])
    assert sorted(m.language or "" for m in plan.matched) == ["en", "es"]
    assert other_show in plan.unmatched_subtitles
    assert len(plan.unmatched_subtitles) == 2


def test_a_title_that_is_a_language_code_is_not_a_language() -> None:
    (match,) = propose_matches([Path("It.mkv")], [Path("It.srt")]).matches
    assert match.method is MatchMethod.EXACT
    assert match.language is None


def test_ranking_puts_the_same_episode_first() -> None:
    subtitles = [Path("Show.S01E01.srt"), Path("zz 1x02.srt"), Path("Other.srt")]
    ranked = rank_subtitles(Path("Show.S01E02.mkv"), subtitles)
    assert [path.name for path in ranked] == [
        "zz 1x02.srt",
        "Show.S01E01.srt",
        "Other.srt",
    ]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Show - 05", "e5"),
        ("[Group] Show - 05v2 [1080p][ABCD1234]", "e5"),
        ("Show_-_05_(720p)", "e5"),
        ("Show - 1071 - Title", "e1071"),
        ("Show Ep 5", "e5"),
        ("Show E05", "e5"),
        ("Show S2 - 05 [1080p]", "s2e5"),
        ("Film - 2012", None),
        ("Film - 05.5", None),
        ("Film-02", None),
        ("Show - 1080p", None),
        ("Wall E 2008", None),
    ],
)
def test_episode_numbers_without_a_season(name: str, expected: str | None) -> None:
    assert extract_identifier(name) == expected


def test_seasonless_numbers_conflict_only_where_comparable() -> None:
    assert identifier_conflict("e5", "e6")
    assert identifier_conflict("e5", "s1e6")
    assert not identifier_conflict("e5", "s1e5")
    assert not identifier_conflict("e30", "s2e5")
    assert identifier_conflict("s1e5", "s2e5")
    assert not identifier_conflict("e5", None)


def test_anime_numbering_pairs_the_right_episode() -> None:
    videos = [Path(f"[Grp] Long Show - 0{n} [1080p].mkv") for n in (5, 6)]
    subtitles = [Path(f"[Other] Long Show - 0{n}.en.srt") for n in (6, 7)]
    plan = propose_matches(videos, subtitles)
    assert [(m.video, m.subtitle) for m in plan.matched] == [(videos[1], subtitles[0])]


def test_a_bare_number_does_not_pair_different_shows() -> None:
    plan = propose_matches([Path("Alpha - 05.mkv")], [Path("Zebra Crossing - 05.srt")])
    assert not plan.matched


def test_nearby_subtitles_are_only_the_videos_own(media_tree: Tree) -> None:
    folder = media_tree(
        [
            "Show.S01E01.mkv",
            "Show.S01E02.mkv",
            "Show.S01E01.en.srt",
            "Show.S01E01.en.synced.srt",
            "Show.S01E02.en.srt",
            "Subs/Show.S01E01/3_French.srt",
            "Subs/Show.S01E02/3_French.srt",
            "Another Film/Show.S01E01.de.srt",
        ]
    )
    found = nearby_subtitles(folder / "Show.S01E01.mkv")
    assert {path.relative_to(folder).as_posix() for path in found} == {
        "Show.S01E01.en.srt",
        "Subs/Show.S01E01/3_French.srt",
    }
