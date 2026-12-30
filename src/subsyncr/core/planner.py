"""Turn reviewed match proposals into queueable jobs."""

from __future__ import annotations

from collections.abc import Iterable
import hashlib
from pathlib import Path

from subsyncr.core.language import parse_subtitle_tags
from subsyncr.core.models import (
    MatchResult,
    OutputPolicy,
    SyncJob,
    SyncOptions,
    default_output_for,
    resolve_output,
)


def rerun_jobs(completed: Iterable[SyncJob], reserved: Iterable[Path]) -> list[SyncJob]:
    """Prepare independent attempts with fresh, non-replacing destinations."""
    taken = {path.resolve() for path in reserved}
    jobs: list[SyncJob] = []
    for original in completed:
        prior = original.effective_output
        output = default_output_for(prior, ".resync")
        number = 2
        while output.resolve() in taken or output.exists() or output.is_symlink():
            output = default_output_for(prior, f".resync-{number}")
            number += 1
        taken.add(output.resolve())
        options = original.options.copy()
        options.files.output_policy = OutputPolicy.BESIDE_SUBTITLE
        options.files.replace_output = False
        job = build_job(
            original.reference_path,
            original.subtitle_path,
            options,
            language=original.language,
        )
        job.output_path = output
        job.reference_track = original.reference_track
        jobs.append(job)
    return jobs


def group_key_for(video: Path) -> str:
    """Stable id shared by every subtitle synced against one video.

    Jobs sharing a key can share a serialized speech array, so only the first
    of them pays to extract audio.
    """
    try:
        identity = str(video.resolve())
    except OSError:
        identity = str(video)
    return hashlib.sha256(identity.encode("utf-8", "replace")).hexdigest()[:16]


def build_job(
    video: Path,
    subtitle: Path,
    options: SyncOptions,
    *,
    output_suffix: str = ".synced",
    language: str | None = None,
    group_key: str | None = None,
) -> SyncJob:
    return SyncJob(
        reference_path=video,
        subtitle_path=subtitle,
        output_path=resolve_output(video, subtitle, options.files, output_suffix),
        options=options.copy(),
        language=(
            language
            if language is not None
            else parse_subtitle_tags(subtitle).label or None
        ),
        group_key=group_key if group_key is not None else group_key_for(video),
    )


def jobs_from_matches(
    matches: Iterable[MatchResult],
    options: SyncOptions,
    *,
    output_suffix: str = ".synced",
    min_confidence: float = 0.0,
) -> list[SyncJob]:
    """Build one job per matched subtitle, skipping unmatched proposals."""
    jobs: list[SyncJob] = []
    keys: dict[Path, str] = {}
    for match in matches:
        if (
            not match.matched
            or match.subtitle is None
            or match.confidence < min_confidence
        ):
            continue
        key = keys.setdefault(match.video, group_key_for(match.video))
        jobs.append(
            build_job(
                match.video,
                match.subtitle,
                options,
                output_suffix=output_suffix,
                language=match.language,
                group_key=key,
            )
        )
    return jobs
