"""Find the subtitles that sit near one video, without scanning a whole library."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from subsyncr.core.language import is_generic_name
from subsyncr.core.matcher import extract_identifier, normalize_name, propose_matches
from subsyncr.core.scanner import scan_media, scan_subtitles

# Deep enough for "Subs/Show.S01E01/English/2.srt".
_MAX_DEPTH = 3


def _relevant_folders(folder: Path, video: Path, depth: int) -> Iterator[Path]:
    """Subfolders that can hold this video's subtitles: "Subs", or its own name.

    A film folder's siblings are other films. Walking those would read an
    entire library, often over a network, to answer a question about one file.
    """
    if depth == 0:
        return
    name = normalize_name(video.stem)
    identifier = extract_identifier(video.stem)
    for child in folder.iterdir():
        named_for_video = normalize_name(child.name) == name or (
            identifier is not None and extract_identifier(child.name) == identifier
        )
        if (named_for_video or is_generic_name(child.name)) and child.is_dir():
            yield child
            yield from _relevant_folders(child, video, depth - 1)


def nearby_subtitles(video: Path, *, output_suffix: str = "") -> list[Path]:
    """Subtitles in or just below the video's folder that match it by name."""
    folder = video.parent
    subtitles: list[Path] = []
    for place in (folder, *_relevant_folders(folder, video, _MAX_DEPTH)):
        subtitles += scan_subtitles(place, recursive=False, output_suffix=output_suffix)
    # The other videos have to compete, or this one would claim their subtitles.
    videos = {video, *scan_media(folder, recursive=False, output_suffix=output_suffix)}
    return [
        match.subtitle
        for match in propose_matches(videos, subtitles).matched
        if match.video == video and match.subtitle is not None
    ]
