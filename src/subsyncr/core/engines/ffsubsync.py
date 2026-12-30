"""The ffsubsync engine: one shared extraction, many subtitles.

ffsubsync is the only engine that can fit a reference once and then align every
subtitle in the group against it, which is where the fifteen-times-per-sibling
speedup comes from. Everything else here exists to work around the fact that
ffsubsync is a command line program we are driving as a library:

* it never returns its alignment score, so ``_ResultScraper`` mines the log,
* it reconfigures the root logger on import, so the import is deferred until
  the worker owns its own process,
* it reports "success" for an alignment it has already decided is bad, so
  ``_classify`` reads the low-quality log line rather than the return value.

The module is named for the tool it drives. Imports are absolute, so
``from ffsubsync.ffsubsync import ...`` below reaches the installed package and
not this module.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
import re
import time
from typing import Any

from subsyncr.core.models import (
    FileOptions,
    OutputPolicy,
    ReferenceKind,
    ReferenceTrack,
)
from subsyncr.core.output import OutputTransaction
from subsyncr.core.scanner import SPEECH_EXTENSIONS, needs_ffmpeg
from subsyncr.core.worker import CancelToken, EventChannel

# Log lines that carry results ffsubsync never returns to its caller.
_SCORE = re.compile(r"^score:\s*(-?\d+(?:\.\d+)?)")
_OFFSET = re.compile(r"^offset seconds:\s*(-?\d+(?:\.\d+)?)")
_SCALE = re.compile(r"^framerate scale factor:\s*(-?\d+(?:\.\d+)?)")
_LOW_QUALITY = re.compile(r"^low-quality alignment \((.*)\); leaving subtitles")


class _ResultScraper(logging.Handler):
    """Forward ffsubsync log records and mine them for hidden results.

    ``item_id`` tags every record with whichever subtitle is being synced, so a
    group's shared extraction and its per-subtitle work stay distinguishable.
    """

    def __init__(self, channel: EventChannel) -> None:
        super().__init__(logging.INFO)
        self._channel = channel
        self.item_id: str | None = None
        self.reset()

    def reset(self) -> None:
        self.score: float | None = None
        self.offset_seconds: float | None = None
        self.framerate_scale_factor: float | None = None
        self.low_quality_reasons: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
        except Exception:
            return
        if match := _SCORE.match(message):
            self.score = float(match[1])
        elif match := _OFFSET.match(message):
            self.offset_seconds = float(match[1])
        elif match := _SCALE.match(message):
            self.framerate_scale_factor = float(match[1])
        elif match := _LOW_QUALITY.match(message):
            self.low_quality_reasons = [
                reason.strip() for reason in match[1].split(";") if reason.strip()
            ]
        self._channel.emit(
            "log", job_id=self.item_id, level=record.levelname, message=message
        )


def build_arguments(spec: dict[str, Any], item: dict[str, Any]) -> list[str]:
    """Translate a group spec plus one of its subtitles into an ffsubsync argv.

    Only the first item builds the namespace; the rest are swapped in afterwards
    by rebinding ``srtin``/``srtout``.
    """
    options: dict[str, Any] = spec.get("options") or {}
    tuning: dict[str, Any] = options.get("ffsubsync") or {}
    files: dict[str, Any] = options.get("files") or {}
    environment: dict[str, Any] = options.get("environment") or {}
    reference = str(spec["reference"])
    arguments = [reference, "-i", str(item["subtitle"])]

    if str(files.get("output_policy", "")) == OutputPolicy.OVERWRITE.value:
        arguments.append("--overwrite-input")
    else:
        # Always explicit. With no -o, ffsubsync writes subtitle bytes straight
        # to stdout, and validate_args calls sys.stdin.isatty() when -i is absent.
        arguments.extend(("-o", str(item["output"])))

    arguments.extend(("--encoding", str(files.get("encoding", "infer"))))
    arguments.extend(("--output-encoding", str(files.get("output_encoding", "utf-8"))))
    arguments.extend(
        ("--max-offset-seconds", str(tuning.get("max_offset_seconds", 60.0)))
    )
    arguments.extend(("--start-seconds", str(int(tuning.get("start_seconds", 0)))))
    arguments.extend(("--frame-rate", str(int(tuning.get("frame_rate", 48000)))))
    arguments.extend(("--non-speech-label", str(tuning.get("non_speech_label", 0.0))))
    arguments.extend(
        ("--apply-offset-seconds", str(tuning.get("apply_offset_seconds", 0.0)))
    )

    # VAD only applies when speech has to be detected in audio. Subtitle and
    # serialized-speech references warn ("Vad specified, but reference was not
    # a movie") and ignore it.
    if needs_ffmpeg(Path(reference)) and tuning.get("vad"):
        arguments.extend(("--vad", str(tuning["vad"])))

    if tuning.get("no_fix_framerate"):
        arguments.append("--no-fix-framerate")
    if tuning.get("gss"):
        arguments.append("--gss")
    if stream := str(tuning.get("reference_stream", "")).strip():
        arguments.extend(("--reference-stream", stream))
    # Align against the video's image-based subtitle track rather than its audio.
    # Only a video has one; an extracted text track or cached speech array has
    # already replaced the reference, and ffprobe would find no PGS in it.
    pgs = str(tuning.get("pgs_ref_stream", "")).strip()
    if pgs and needs_ffmpeg(Path(reference)):
        arguments.append("--pgs-ref-stream")
        if pgs != "auto":
            arguments.append(pgs)
    if ffmpeg_path := str(environment.get("ffmpeg_path", "")).strip():
        arguments.extend(("--ffmpeg-path", ffmpeg_path))

    if (split_penalty := tuning.get("split_penalty")) is not None:
        arguments.extend(("--split-penalty", str(split_penalty)))
    if tuning.get("multi_segment_sync"):
        arguments.append("--multi-segment-sync")
        arguments.extend(("--segment-count", str(int(tuning.get("segment_count", 8)))))
    if (max_duration := tuning.get("max_duration_seconds")) is not None:
        arguments.extend(("--max-duration-seconds", str(max_duration)))

    if tuning.get("skip_sync_on_low_quality"):
        arguments.append("--skip-sync-on-low-quality")
        arguments.extend(("--min-score", str(tuning.get("min_score", 0.0))))
        arguments.extend(
            (
                "--quality-max-offset-seconds",
                str(tuning.get("quality_max_offset_seconds", 30.0)),
            )
        )
        arguments.extend(
            (
                "--max-framerate-deviation",
                str(tuning.get("max_framerate_deviation", 0.1)),
            )
        )

    return arguments


def aligned_against(spec: dict[str, Any]) -> str:
    """What the group was aligned against, for a failure message.

    Empty when the queue never resolved a track: an explicit specifier or an
    old job, where naming a guess would mislead more than it helps.
    """
    track = ReferenceTrack.from_dict(spec.get("reference_track"))
    if track is None or track.kind is ReferenceKind.AUDIO:
        return "the audio" if track is not None else ""
    reference = Path(str(spec.get("reference", "")))
    if track.kind is ReferenceKind.TEXT and needs_ffmpeg(reference):
        return "the audio"  # The text track failed to extract.
    if track.kind is ReferenceKind.PGS:
        tuning = (spec.get("options") or {}).get("ffsubsync") or {}
        stream = str(tuning.get("pgs_ref_stream", "")).strip()
        if needs_ffmpeg(reference) and not stream:
            return "the audio"
    return track.with_stream()


def _classify(
    synced: bool, output: Path, scraper: _ResultScraper, against: str = ""
) -> tuple[str, str]:
    """Turn ffsubsync's ambiguous signals into one status and a message."""
    if scraper.low_quality_reasons:
        # ffsubsync wrote the *original* subtitles to the output path, so the
        # file existing proves nothing here.
        return "skipped_low_quality", "; ".join(scraper.low_quality_reasons)
    if synced and output.is_file():
        return "succeeded", ""
    if synced:
        return "failed", f"ffsubsync reported success but wrote no output to {output}"
    if against:
        return "failed", f"ffsubsync could not align these files against {against}"
    return "failed", "ffsubsync could not align these files"


def run_group(spec: dict[str, Any], channel: EventChannel, cancel: CancelToken) -> int:
    """Sync every subtitle in the group against one shared extraction."""
    # Imported here so claim_stdout() runs first and the basicConfig side effect
    # of this import lands in a process we own.
    from ffsubsync.ffsubsync import (
        make_parser,
        make_reference_pipe,
        try_sync,
        validate_and_transform_args,
    )
    import numpy as np

    items: list[dict[str, Any]] = list(spec.get("items") or [])
    if not items:
        return 0
    options: dict[str, Any] = spec.get("options") or {}
    file_options = FileOptions.from_dict(options.get("files"))

    scraper = _ResultScraper(channel)
    logger = logging.getLogger("ffsubsync")
    logger.addHandler(scraper)

    def fail_all(message: str) -> None:
        for item in items:
            channel.emit(
                "result",
                job_id=item["id"],
                status="failed",
                return_code=1,
                error=message,
                duration_seconds=0.0,
            )

    try:
        arguments = build_arguments(spec, items[0])
        channel.emit("started", pid=os.getpid(), argv=arguments, items=len(items))

        args = validate_and_transform_args(make_parser().parse_args(arguments))
        if args is None:
            fail_all("ffsubsync rejected these arguments")
            return 1

        against = aligned_against(spec)
        last_fraction = -1.0
        reference_path = Path(args.reference)
        if getattr(args, "pgs_ref_stream", None) is not None:
            stage = "Reading PGS timings"
        elif reference_path.suffix.lower() in SPEECH_EXTENSIONS:
            stage = "Loading saved timings"
        elif not needs_ffmpeg(reference_path):
            stage = "Reading subtitle timings"
        elif getattr(args, "multi_segment_sync", False):
            stage = "Sampling audio"
        else:
            stage = "Analyzing audio"

        def on_progress(info: Any) -> None:
            nonlocal last_fraction
            raw = getattr(info, "fraction", None)
            fraction = float(raw) if raw is not None else None
            if fraction is not None and abs(fraction - last_fraction) < 0.005:
                return  # Don't flood the pipe with sub-percent updates.
            if fraction is not None:
                last_fraction = fraction
            channel.emit("progress", job_id=None, fraction=fraction, stage=stage)

        # The expensive step, paid once for the whole group.
        extraction_started = time.monotonic()
        channel.emit("progress", job_id=None, fraction=None, stage=stage)
        reference_pipe = make_reference_pipe(args, progress_handler=on_progress)
        reference_pipe.fit(args.reference)
        if cancel.cancelled:
            for item in items:
                channel.emit(
                    "result",
                    job_id=item["id"],
                    status="cancelled",
                    return_code=1,
                    error="Cancelled",
                    duration_seconds=0.0,
                )
            return 1
        extraction_seconds = time.monotonic() - extraction_started
        channel.emit("extracted", seconds=extraction_seconds)

        if spec.get("speech_output"):
            # The parent owns this unique file inside its cache directory.
            # Never create or harvest a sidecar beside the user's media.
            try:
                np.savez_compressed(
                    str(spec["speech_output"]),
                    speech=reference_pipe.transform(args.reference),
                )
            except Exception as exc:
                channel.emit(
                    "log",
                    job_id=None,
                    level="WARNING",
                    message=f"could not cache speech: {exc}",
                )

        for index, item in enumerate(items):
            if cancel.cancelled:
                # Stopping between subtitles keeps the results already earned;
                # a hard kill mid-alignment would lose them.
                channel.emit(
                    "result",
                    job_id=item["id"],
                    status="cancelled",
                    return_code=1,
                    error="Cancelled",
                    duration_seconds=0.0,
                )
                continue
            started = time.monotonic()
            scraper.reset()
            scraper.item_id = str(item["id"])
            subtitle = Path(str(item["subtitle"]))
            output = Path(str(item["output"]))
            channel.emit(
                "progress", job_id=str(item["id"]), fraction=None, stage="Aligning"
            )
            try:
                with OutputTransaction(subtitle, output, file_options) as transaction:
                    # Rebind both paths for every item. Even overwrite mode uses
                    # an explicit temporary output so a failed encoder cannot
                    # truncate the only good copy of a subtitle.
                    args.overwrite_input = False
                    args.srtin = [str(subtitle)]
                    args.srtout = str(transaction.staging)
                    result: dict[str, Any] = {}
                    synced = bool(try_sync(args, reference_pipe, result))
                    status, error = _classify(
                        synced, transaction.staging, scraper, against
                    )
                    if cancel.cancelled:
                        status, error = "cancelled", "Cancelled"
                    elif status == "succeeded":
                        channel.emit(
                            "progress",
                            job_id=str(item["id"]),
                            fraction=None,
                            stage="Saving synced subtitle",
                        )
                        transaction.commit()
                channel.emit(
                    "result",
                    job_id=str(item["id"]),
                    status=status,
                    return_code=0,
                    offset_seconds=(
                        _as_float(result.get("offset_seconds"))
                        if result.get("offset_seconds") is not None
                        else scraper.offset_seconds
                    ),
                    framerate_scale_factor=(
                        _as_float(result.get("framerate_scale_factor"))
                        if result.get("framerate_scale_factor") is not None
                        else scraper.framerate_scale_factor
                    ),
                    score=scraper.score,
                    quality_reasons=scraper.low_quality_reasons,
                    error=error,
                    # Only the first subtitle is charged for the shared
                    # extraction; the rest genuinely cost what they cost.
                    duration_seconds=(time.monotonic() - started)
                    + (extraction_seconds if index == 0 else 0.0),
                    shared_extraction=index > 0,
                )
            except Exception as exc:
                channel.emit(
                    "result",
                    job_id=str(item["id"]),
                    status="failed",
                    return_code=1,
                    error=str(exc) or type(exc).__name__,
                    duration_seconds=time.monotonic() - started,
                )
        return 0
    except Exception as exc:
        fail_all(str(exc) or type(exc).__name__)
        return 1
    finally:
        logger.removeHandler(scraper)
        scraper.close()


def _as_float(value: object) -> float | None:
    return float(value) if isinstance(value, int | float) else None
