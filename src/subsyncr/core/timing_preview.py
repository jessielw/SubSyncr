"""Compare cue timings across the original and saved text subtitles."""

from __future__ import annotations

from collections import Counter
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from unicodedata import normalize

import pysubs2
from pysubs2.exceptions import Pysubs2Error

from subsyncr.core import encoding, subtitles
from subsyncr.core.models import SyncJob
from subsyncr.core.output import backup_path_for, same_path


class PreviewError(ValueError):
    """The available subtitle files cannot be compared."""


@dataclass(frozen=True, slots=True)
class Cue:
    start_ms: int
    end_ms: int
    text: str


@dataclass(frozen=True, slots=True)
class TimingSample:
    before: Cue
    after: Cue

    @property
    def shift_ms(self) -> int:
        return self.after.start_ms - self.before.start_ms


@dataclass(frozen=True, slots=True)
class TimingPreview:
    original: Path
    synced: Path
    original_count: int
    matched_count: int
    samples: tuple[TimingSample, ...]
    modified_since_sync: tuple[str, ...] = ()


def _read_cues(path: Path, configured_encoding: str, label: str) -> list[Cue]:
    try:
        track = pysubs2.load(path, encoding=encoding.resolve(path, configured_encoding))
    except FileNotFoundError as exc:
        raise PreviewError(f"The {label} is missing.\n{path}") from exc
    except (OSError, ValueError, LookupError, ArithmeticError, Pysubs2Error) as exc:
        raise PreviewError(f"Could not read the {label}.\n{path}\n{exc}") from exc

    cues = []
    for event in sorted(track.events):
        if event.is_text and (text := " ".join(event.plaintext.split())):
            cues.append(Cue(event.start, event.end, normalize("NFC", text)))
    if not cues:
        raise PreviewError(f"The {label} has no readable text cues.\n{path}")
    return cues


def _match_cues(before: list[Cue], after: list[Cue]) -> list[TimingSample]:
    original_text = [cue.text for cue in before]
    synced_text = [cue.text for cue in after]
    if original_text == synced_text:
        # An unchanged sequence also gives repeated lines a reliable position.
        return [TimingSample(old, new) for old, new in zip(before, after, strict=True)]

    # If cues were dropped or reordered, a repeated line could be a different
    # occurrence. Only pair text that occurs once on each side in that case.
    original_counts = Counter(original_text)
    synced_counts = Counter(synced_text)
    synced_cues = {cue.text: cue for cue in after if synced_counts[cue.text] == 1}
    return [
        TimingSample(cue, synced_cues[cue.text])
        for cue in before
        if original_counts[cue.text] == 1 and cue.text in synced_cues
    ]


def compare_job_timings(
    job: SyncJob, *, finished_at: float | None = None
) -> TimingPreview:
    """Read and compare the files currently on disk for a completed job."""
    original = job.subtitle_path
    synced = job.effective_output
    if not subtitles.convertible(original) or not subtitles.convertible(synced):
        raise PreviewError("Timing preview is available for text subtitles.")

    files = job.options.files
    original_label = "original subtitle"
    if files.overwrite_input:
        if not files.backup_before_overwrite:
            raise PreviewError(
                "This job overwrote the original with backups turned off."
            )
        original = backup_path_for(original)
        original_label = "original backup"

    output_encoding = files.output_encoding
    if output_encoding.strip().casefold() in {"same", "source", "input"}:
        output_encoding = "infer"
    before = _read_cues(original, files.encoding, original_label)
    after = _read_cues(synced, output_encoding, "synced subtitle")
    try:
        same_file = same_path(original, synced)
    except OSError as exc:
        raise PreviewError(f"Could not resolve the subtitle paths.\n{exc}") from exc
    if same_file:
        raise PreviewError("The original and synced paths point to the same file.")
    matches = _match_cues(before, after)
    if not matches:
        raise PreviewError("No matching text cues could be confirmed in these files.")

    samples = tuple(matches)
    if len(matches) > 3:
        midpoint = (before[0].start_ms + before[-1].start_ms) / 2
        middle = min(
            matches[1:-1], key=lambda match: abs(match.before.start_ms - midpoint)
        )
        samples = (matches[0], middle, matches[-1])
    modified = []
    if finished_at is not None:
        for path, label in ((original, original_label), (synced, "synced subtitle")):
            with suppress(OSError):
                if path.stat().st_mtime > finished_at:
                    modified.append(label)
    return TimingPreview(
        original, synced, len(before), len(matches), samples, tuple(modified)
    )
