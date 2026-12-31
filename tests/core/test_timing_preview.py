"""Compare timings from actual subtitle files, including in-place results."""

from collections.abc import Callable
import os
from pathlib import Path

import pysubs2
import pytest

from subsyncr.core.models import SyncJob
from subsyncr.core.output import backup_original, backup_path_for
from subsyncr.core.timing_preview import PreviewError, compare_job_timings


def _write(path: Path, timings: list[tuple[int, str]]) -> None:
    track = pysubs2.SSAFile()
    for start, text in timings:
        cue = pysubs2.SSAEvent(start=start, end=start + 1000)
        cue.plaintext = text
        track.append(cue)
    track.save(path)


def test_samples_show_the_saved_shift_at_three_points(
    make_job: Callable[..., SyncJob],
) -> None:
    job = make_job()
    before = [(1000, "One"), (2000, "Two"), (9500, "Three"), (19000, "Four")]
    after = [(2000, "One"), (3000, "Two"), (9000, "Three"), (18500, "Four")]
    _write(job.subtitle_path, before)
    _write(job.output_path, after)

    preview = compare_job_timings(job)

    assert preview.original_count == preview.matched_count == 4
    assert [cue.before.text for cue in preview.samples] == ["One", "Three", "Four"]
    assert [cue.shift_ms for cue in preview.samples] == [1000, -500, -500]
    assert preview.samples[-1].after.end_ms == 19500


def test_dropped_cues_do_not_shift_text_pairings(
    make_job: Callable[..., SyncJob],
) -> None:
    job = make_job()
    job.output_path = job.output_path.with_suffix(".ass")
    _write(job.subtitle_path, [(1000, "Yes"), (3000, "Next\nline"), (6000, "Yes")])
    _write(job.output_path, [(3200, "Next line"), (6200, "Yes")])

    preview = compare_job_timings(job)

    assert preview.matched_count == 1
    assert preview.samples[0].before.text == "Next line"
    assert preview.samples[0].shift_ms == 200


def test_overwrite_preview_reads_the_original_backup(
    make_job: Callable[..., SyncJob],
) -> None:
    job = make_job()
    job.options.files.overwrite_input = True
    _write(job.subtitle_path, [(1000, "One")])
    backup = backup_original(job.subtitle_path)
    _write(job.subtitle_path, [(2000, "One")])

    preview = compare_job_timings(job)

    assert preview.original == backup
    assert preview.synced == job.subtitle_path
    assert preview.samples[0].shift_ms == 1000


def test_missing_backup_cannot_be_reconstructed(
    make_job: Callable[..., SyncJob],
) -> None:
    job = make_job()
    job.options.files.overwrite_input = True
    _write(job.subtitle_path, [(1000, "One")])

    with pytest.raises(PreviewError, match="original backup is missing"):
        compare_job_timings(job)
    assert not backup_path_for(job.subtitle_path).exists()


def test_old_history_preview_flags_a_replaced_output(
    make_job: Callable[..., SyncJob],
) -> None:
    job = make_job()
    _write(job.subtitle_path, [(1000, "One")])
    _write(job.output_path, [(3000, "One")])
    os.utime(job.subtitle_path, (100, 100))
    os.utime(job.output_path, (300, 300))

    preview = compare_job_timings(job, finished_at=200)

    assert preview.modified_since_sync == ("synced subtitle",)
    assert preview.samples[0].shift_ms == 2000
