"""Pair video files with subtitle files by filename.

Tiers run strictest first: episode identifier, identical name, the folder a
generically named subtitle sits in, then name similarity. An ambiguous key never
produces a confident match.

Unlike a naive pairing, the unit of matching is a video against a *group* of
subtitles that differ only by language tag. One video legitimately owns
``ep.en.srt``, ``ep.es.srt`` and ``ep.en.forced.srt`` at once.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
import re
import unicodedata

from rapidfuzz import fuzz

from subsyncr.core.language import SubtitleTags, is_generic_name, parse_subtitle_tags
from subsyncr.core.models import MatchMethod, MatchResult

DEFAULT_THRESHOLD = 75.0

# How close the runner-up may be before a fuzzy match is flagged for review.
_AMBIGUITY_MARGIN = 5.0

_IDENTIFIER_PATTERNS = (
    re.compile(
        r"(?i)(?<![^\W_])s(?P<season>\d{1,3})[ ._-]*e(?P<episode>\d{1,4})(?!\d)"
    ),
    re.compile(r"(?i)(?<![^\W_])(?P<season>\d{1,3})x(?P<episode>\d{1,4})(?!\d)"),
    re.compile(
        r"(?i)\bseason[ ._-]*(?P<season>\d{1,3})"
        r"[ ._-]*episode[ ._-]*(?P<episode>\d{1,4})\b"
    ),
    # "Show S2 - 05", the usual fansub form for later seasons.
    re.compile(
        r"(?i)(?<![^\W_])s(?P<season>\d{1,2})[ ._]+-[ ._]+"
        r"(?P<episode>\d{2,4})(?:v\d)?(?=$|[ _\[(]|\.(?!\d))"
    ),
)
# An episode with no season: "Show - 05", "Show - 05v2 [1080p]", "Show Ep 5".
# The dash form needs its separators and rejects years, so "Film-2" and
# "Film - 2012" are left alone.
_EPISODE_PATTERNS = (
    re.compile(
        r"(?i)[ ._]-[ ._]+(?!(?:19|20)\d{2}(?!\d))"
        r"(?P<episode>\d{2,4})(?:v\d)?(?=$|[ _\[(]|\.(?!\d))"
    ),
    re.compile(r"(?i)(?<![^\W_])(?:episode|ep)[ ._-]*(?P<episode>\d{1,4})(?!\d)"),
    re.compile(r"(?i)(?<![^\W_])e(?P<episode>\d{2,4})(?![^\W_])"),
)
_DATE_PATTERN = re.compile(
    r"(?<!\d)(?P<year>19\d{2}|20\d{2})[ ._-]"
    r"(?P<month>0?[1-9]|1[0-2])[ ._-]"
    r"(?P<day>0?[1-9]|[12]\d|3[01])(?!\d)"
)
_NOISE_PATTERN = re.compile(
    r"(?i)\b(?:2160p|1080p|720p|576p|480p|uhd|bluray|blu[ ._-]?ray|web[ ._-]?dl|"
    r"webrip|hdtv|dvdrip|dvd|remux|x26[45]|h26[45]|hevc|avc|av1|aac|ac3|eac3|"
    r"dts(?:[ ._-]?hd)?(?:[ ._-]?ma)?|truehd|atmos|flac|opus|"
    r"proper|repack|internal|limited|extended|uncut|unrated|amzn|nf|dsnp|hmax|"
    r"atvp|pcok|stan|hdr10\+?|hdr|dv|dolby[ ._-]?vision|sdr|10bit|8bit)\b"
)


_YEAR_PATTERN = re.compile(r"\b(?:19|20)\d{2}\b")

# How far above a generically named subtitle to look for its video.
_FOLDER_LEVELS = 3


def extract_identifier(text: str) -> str | None:
    """A season/episode or air-date key, if the name carries one."""
    normalized = unicodedata.normalize("NFKC", text)
    for pattern in _IDENTIFIER_PATTERNS:
        if match := pattern.search(normalized):
            return f"s{int(match['season'])}e{int(match['episode'])}"
    if match := _DATE_PATTERN.search(normalized):
        return (
            f"d{int(match['year']):04d}{int(match['month']):02d}{int(match['day']):02d}"
        )
    for pattern in _EPISODE_PATTERNS:
        if match := pattern.search(normalized):
            return f"e{int(match['episode'])}"
    return None


def normalize_name(text: str) -> str:
    """Strip release noise and punctuation so two names can be compared."""
    normalized = unicodedata.normalize("NFKC", text).casefold()
    normalized = _NOISE_PATTERN.sub(" ", normalized)
    normalized = re.sub(r"[\[\](){}]", " ", normalized)
    normalized = re.sub(r"[^\w]+", " ", normalized, flags=re.UNICODE)
    return " ".join(normalized.split())


def identifier_conflict(video: str | None, subtitle: str | None) -> bool:
    """Whether two identifiers that can be compared name different episodes."""
    if not video or not subtitle:
        return False
    if {video[0], subtitle[0]} == {"s", "e"}:
        # Without a season, "05" can only be held against season one: a later
        # season may be numbered from the start of the show.
        video, subtitle = video.removeprefix("s1"), subtitle.removeprefix("s1")
    return video[0] == subtitle[0] and video != subtitle


def _title(text: str) -> str:
    """The show name ahead of an episode identifier, without its year."""
    normalized = unicodedata.normalize("NFKC", text)
    # Fansubs lead with the group: "[Group] Show - 05".
    normalized = re.sub(r"^\s*\[[^\]]*\]", "", normalized)
    for pattern in (*_IDENTIFIER_PATTERNS, _DATE_PATTERN, *_EPISODE_PATTERNS):
        if match := pattern.search(normalized):
            normalized = normalized[: match.start()]
            break
    return normalize_name(_YEAR_PATTERN.sub(" ", normalize_name(normalized)))


def _same_show(video: str, subtitle: str) -> bool:
    """Whether the titles ahead of two episode numbers agree."""
    left, right = _title(video), _title(subtitle)
    return bool(left) and (not right or fuzz.ratio(left, right) >= DEFAULT_THRESHOLD)


def _similarity(left: str, right: str) -> float:
    return max(
        fuzz.WRatio(left, right),
        fuzz.token_sort_ratio(left, right),
        fuzz.token_set_ratio(left, right),
    )


def rank_subtitles(video: Path, subtitles: Iterable[Path]) -> list[Path]:
    """Subtitles ordered by how likely each is to belong to this video."""
    name = normalize_name(video.stem)
    identifier = extract_identifier(video.stem)

    def order(path: Path) -> tuple[bool, float, str]:
        base = parse_subtitle_tags(path).base_stem
        same = identifier is not None and extract_identifier(base) == identifier
        return not same, -_similarity(name, normalize_name(base)), str(path).casefold()

    return sorted(subtitles, key=order)


@dataclass(slots=True)
class SubtitleGroup:
    """Subtitles that describe the same content in different languages."""

    key: str
    identifier: str | None
    entries: list[tuple[Path, SubtitleTags]] = field(default_factory=list)

    @property
    def paths(self) -> list[Path]:
        return [path for path, _ in self.entries]

    @property
    def sample(self) -> Path:
        return self.entries[0][0]


@dataclass(frozen=True, slots=True)
class MatchPlan:
    """Everything the review UI needs to show a proposed batch."""

    matches: tuple[MatchResult, ...]
    unmatched_subtitles: tuple[Path, ...]

    @property
    def matched(self) -> tuple[MatchResult, ...]:
        return tuple(match for match in self.matches if match.matched)

    @property
    def unmatched_videos(self) -> tuple[Path, ...]:
        return tuple(match.video for match in self.matches if not match.matched)


def build_subtitle_groups(subtitles: Iterable[Path]) -> list[SubtitleGroup]:
    """Collapse subtitles into one group per underlying episode/title."""
    groups: dict[str, SubtitleGroup] = {}
    for path in sorted(set(subtitles), key=lambda item: str(item).casefold()):
        tags = parse_subtitle_tags(path)
        # Fall back to the raw stem when tag stripping consumed everything.
        base = tags.base_stem or path.stem
        key = normalize_name(base) or path.stem.casefold()
        group = groups.get(key)
        if group is None:
            group = SubtitleGroup(key=key, identifier=extract_identifier(base))
            groups[key] = group
        group.entries.append((path, tags))
    return [groups[key] for key in sorted(groups)]


def _unrelated_numbering(video: Path, group: SubtitleGroup) -> bool:
    """Whether a bare episode number is all that two names have in common.

    "Alpha - 05" and "Zebra - 05" score as similar on the strength of the "05".
    """
    if not (group.identifier or "").startswith("e"):
        return False
    left, right = _title(video.stem), _title(group.sample.stem)
    return bool(left and right) and (
        fuzz.token_set_ratio(left, right) < DEFAULT_THRESHOLD
    )


def _unique_by[T](
    items: Sequence[T], key_func: Callable[[T], str | None]
) -> dict[str, T]:
    """Map key -> item, keeping only keys claimed by exactly one item."""
    buckets: defaultdict[str, list[T]] = defaultdict(list)
    for item in items:
        if key := key_func(item):
            buckets[key].append(item)
    return {key: values[0] for key, values in buckets.items() if len(values) == 1}


def _results_for(
    video: Path,
    group: SubtitleGroup,
    method: MatchMethod,
    confidence: float,
    reasons: tuple[str, ...],
) -> list[MatchResult]:
    shared = reasons
    if len(group.entries) > 1:
        shared += (f"{len(group.entries)} subtitle variants share this video",)
    return [
        MatchResult(
            video=video,
            subtitle=path,
            confidence=confidence,
            method=method,
            language=tags.label or None,
            reasons=shared,
        )
        for path, tags in group.entries
    ]


def _folder_locator(videos: Sequence[Path]) -> Callable[[Path], Path | None]:
    """Find the video a generic name like ``Subs/Show.S01E01/2_English.srt`` means."""
    by_name = _unique_by(videos, lambda path: normalize_name(path.stem))
    by_identifier = _unique_by(videos, lambda path: extract_identifier(path.stem))
    inside: defaultdict[Path, list[Path]] = defaultdict(list)
    for video in videos:
        for folder in video.parents:
            inside[folder].append(video)

    def locate(subtitle: Path) -> Path | None:
        if not is_generic_name(subtitle.stem):
            return None
        for folder in list(subtitle.parents)[:_FOLDER_LEVELS]:
            if video := by_name.get(normalize_name(folder.name)):
                return video
            if identifier := extract_identifier(folder.name):
                # A folder for an episode we do not have belongs to no one.
                return by_identifier.get(identifier)
            if contained := inside.get(folder):
                return contained[0] if len(contained) == 1 else None
            if not is_generic_name(folder.name):
                # Named after something else, so nothing above it can tell.
                return None
        return None

    return locate


def propose_matches(
    videos: Iterable[Path],
    subtitles: Iterable[Path],
    *,
    threshold: float = DEFAULT_THRESHOLD,
) -> MatchPlan:
    """Propose a video/subtitle pairing for every video supplied."""
    ordered_videos = sorted(set(videos), key=lambda path: str(path).casefold())
    supplied = sorted(set(subtitles), key=lambda path: str(path).casefold())
    groups = build_subtitle_groups(supplied)
    identifiers = {path: extract_identifier(path.stem) for path in ordered_videos}

    claimed_videos: set[Path] = set()
    claimed_groups: set[str] = set()
    results: dict[Path, list[MatchResult]] = {}

    def lock(
        video_key: Callable[[Path], str | None],
        group_key: Callable[[SubtitleGroup], str | None],
        method: MatchMethod,
        reason: Callable[[str], str],
    ) -> None:
        free_videos = [path for path in ordered_videos if path not in claimed_videos]
        free_groups = [group for group in groups if group.key not in claimed_groups]
        video_map = _unique_by(free_videos, video_key)
        group_map = _unique_by(free_groups, group_key)
        for key in sorted(video_map.keys() & group_map.keys()):
            video = video_map[key]
            group = group_map[key]
            if identifier_conflict(identifiers[video], group.identifier):
                continue
            if (
                method is MatchMethod.IDENTIFIER
                and key.startswith("e")
                and not _same_show(video.stem, group.sample.stem)
            ):
                # A bare number is too weak to pair two differently named shows.
                continue
            claimed_videos.add(video)
            claimed_groups.add(group.key)
            results[video] = _results_for(video, group, method, 100.0, (reason(key),))

    lock(
        identifiers.get,
        lambda group: group.identifier,
        MatchMethod.IDENTIFIER,
        lambda key: f"episode identifier {key} is unique on both sides",
    )
    lock(
        lambda path: normalize_name(path.stem),
        lambda group: group.key,
        MatchMethod.EXACT,
        lambda _: "normalized filenames are identical",
    )

    def attach(
        video: Path,
        entries: Iterable[tuple[Path, SubtitleTags]],
        method: MatchMethod,
        reason: str,
    ) -> None:
        """Add subtitles to a video, never a second take on a variant it has."""
        found = results.setdefault(video, [])
        taken = {
            parse_subtitle_tags(match.subtitle).variant_key
            for match in found
            if match.subtitle is not None
        }
        fresh = [entry for entry in entries if entry[1].variant_key not in taken]
        if fresh:
            group = SubtitleGroup(key="", identifier=None, entries=fresh)
            found.extend(_results_for(video, group, method, 100.0, (reason,)))
            claimed_videos.add(video)
        if not found:
            del results[video]

    # Tier 3: subtitles whose own names say nothing but whose folder does.
    locate = _folder_locator(ordered_videos)
    located: defaultdict[Path, list[tuple[Path, SubtitleTags]]] = defaultdict(list)
    for group in groups:
        if group.key in claimed_groups:
            continue
        rest: list[tuple[Path, SubtitleTags]] = []
        for entry in group.entries:
            if (owner := locate(entry[0])) is not None:
                located[owner].append(entry)
            else:
                rest.append(entry)
        group.entries = rest
    for owner, entries in located.items():
        attach(
            owner, entries, MatchMethod.FOLDER, "the folder it is in names this video"
        )
    # Unclaimed ones are still reported as leftovers, from the scan itself.
    groups = [group for group in groups if group.entries]

    # Tier 4: fuzzy. Greedy, highest score first, still 1:1 video<->group.
    free_videos = [path for path in ordered_videos if path not in claimed_videos]
    free_groups = [group for group in groups if group.key not in claimed_groups]
    scores: dict[tuple[Path, str], float] = {}
    conflicts: defaultdict[Path, list[tuple[float, str]]] = defaultdict(list)
    for video in free_videos:
        left = normalize_name(video.stem)
        for group in free_groups:
            if _unrelated_numbering(video, group):
                continue
            score = _similarity(left, group.key)
            if identifier_conflict(identifiers[video], group.identifier):
                if score >= threshold:
                    conflicts[video].append((score, group.key))
            else:
                scores[video, group.key] = score

    per_video: defaultdict[Path, list[float]] = defaultdict(list)
    for (video, _), score in scores.items():
        per_video[video].append(score)
    for ranking in per_video.values():
        ranking.sort(reverse=True)

    by_key = {group.key: group for group in free_groups}
    ranked = sorted(
        scores.items(),
        key=lambda item: (-item[1], str(item[0][0]).casefold(), item[0][1]),
    )
    for (video, group_key), score in ranked:
        if score < threshold or video in claimed_videos or group_key in claimed_groups:
            continue
        reasons = [f"name similarity {score:.0f}%"]
        ranking = per_video[video]
        if len(ranking) > 1 and ranking[0] - ranking[1] < _AMBIGUITY_MARGIN:
            reasons.append(f"runner-up scored {ranking[1]:.0f}% - verify this pairing")
        claimed_videos.add(video)
        claimed_groups.add(group_key)
        results[video] = _results_for(
            video, by_key[group_key], MatchMethod.FUZZY, score, tuple(reasons)
        )

    # Languages often come from different release groups, so one episode can own
    # several differently named groups. The show still has to agree.
    for identifier, video in _unique_by(ordered_videos, identifiers.get).items():
        siblings = [
            group
            for group in groups
            if group.key not in claimed_groups and group.identifier == identifier
        ]
        siblings.sort(key=lambda group: -_similarity(video.stem, group.key))
        for group in siblings:
            if _same_show(video.stem, group.sample.stem):
                attach(
                    video,
                    group.entries,
                    MatchMethod.IDENTIFIER,
                    f"same episode {identifier} under another release name",
                )

    matches: list[MatchResult] = []
    for video in ordered_videos:
        if video not in results:
            candidates = [
                (score, key)
                for score, key in conflicts[video]
                if key not in claimed_groups
            ]
            if candidates:
                score, key = max(candidates, key=lambda candidate: candidate[0])
                group = by_key[key]
                results[video] = _results_for(
                    video,
                    group,
                    MatchMethod.CONFLICT,
                    score,
                    (
                        f"Episode or date conflict: video {identifiers[video]}, "
                        f"subtitle {group.identifier}. Verify before including.",
                    ),
                )
        matches.extend(
            results.get(
                video,
                [
                    MatchResult(
                        video=video,
                        subtitle=None,
                        confidence=0.0,
                        method=MatchMethod.UNMATCHED,
                        reasons=("no candidate reached the similarity threshold",),
                    )
                ],
            )
        )

    paired = {match.subtitle for match in matches if match.matched}
    leftovers = tuple(path for path in supplied if path not in paired)
    return MatchPlan(matches=tuple(matches), unmatched_subtitles=leftovers)
