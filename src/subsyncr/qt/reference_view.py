"""Review and pin the exact video reference before jobs can start."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from queue import Empty, SimpleQueue
import threading

from PySide6.QtCore import Signal
from PySide6.QtGui import QBrush
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHeaderView,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from subsyncr.core import reference
from subsyncr.core.embedded import Track
from subsyncr.core.engine import can_choose_reference, first_capable
from subsyncr.core.engines import EngineId
from subsyncr.core.language import canonical
from subsyncr.core.models import ReferenceKind, ReferenceTrack, SyncJob
from subsyncr.qt.palette import warn_color
from subsyncr.qt.widgets import enable_row_stripes

TrackReader = Callable[[Path, str], list[Track] | None]


def _label(pick: ReferenceTrack, tracks: list[Track]) -> str:
    track = next((item for item in tracks if item.index == pick.index), None)
    parts = [pick.with_stream()]
    if track is not None:
        if track.forced:
            parts.append("forced")
        elif track.is_partial:
            parts.append("partial")
        if track.default:
            parts.append("default")
        if track.hearing_impaired:
            parts.append("SDH")
    return " · ".join(parts)


class ReferenceDialog(QDialog):
    _track_read = Signal(object, object)

    def __init__(
        self,
        jobs: list[SyncJob],
        read: TrackReader,
        parent: QWidget,
        *,
        rerun: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(
            "Rerun with another track" if rerun else "Review reference tracks"
        )
        self.resize(1050 if rerun else 900, 500)
        self._groups: dict[Path, list[SyncJob]] = {}
        for job in jobs:
            self._groups.setdefault(job.reference_path, []).append(job)
        self._found: dict[Path, list[Track] | None] = {}
        self._choices: list[ReferenceTrack | reference.LanguageChoice | None] = []
        self._controls: list[QComboBox] = []
        self._picks: dict[str, ReferenceTrack | None] = {}
        self.preview: dict[str, str] = {}
        self._stop = threading.Event()

        self.batch = QComboBox(self)
        self.batch.setAccessibleName("Batch reference")
        self.batch.setEnabled(False)
        self.table = QTableWidget(len(self._groups), 4 if rerun else 3, self)
        headers = ["Video", "Reference track", "Override"]
        if rerun:
            headers.append("Input → rerun output")
        self.table.setHorizontalHeaderLabels(headers)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch
        )
        enable_row_stripes(self.table)
        self.status = QLabel(self)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        self.apply_button = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.apply_button.setText("Queue rerun" if rerun else "Apply references")
        self.apply_button.setEnabled(False)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Batch reference", self))
        layout.addWidget(self.batch)
        layout.addWidget(self.table)
        layout.addWidget(self.status)
        layout.addWidget(self.buttons)
        for row, (video, group) in enumerate(self._groups.items()):
            self._cell(row, 0, video.name, str(video))
            if rerun:
                files = "\n".join(
                    f"{job.subtitle_path.name} → {job.output_path.name}"
                    for job in group
                )
                detail = "\n".join(
                    f"Input  {job.subtitle_path}\nOutput  {job.output_path}"
                    for job in group
                )
                self._cell(row, 3, files, detail)
        if rerun:
            self.table.resizeRowsToContents()
        self._track_read.connect(self._receive_tracks)
        stop = self._stop
        self.finished.connect(lambda _: stop.set())
        self.destroyed.connect(lambda _: stop.set())
        self._show_progress(0)
        self._start_probes(read)

    def _cell(
        self,
        row: int,
        column: int,
        text: str,
        tooltip: str = "",
        *,
        warning: bool = False,
    ) -> None:
        item = QTableWidgetItem(text)
        item.setToolTip(tooltip or text)
        if warning:
            item.setForeground(QBrush(warn_color(self.palette())))
        self.table.setItem(row, column, item)

    def _show_progress(self, count: int) -> None:
        self.status.setText(f"Reading tracks · {count} of {len(self._groups)} videos")

    def _start_probes(self, read: TrackReader) -> None:
        pending: SimpleQueue[tuple[Path, tuple[str, ...]]] = SimpleQueue()
        for video, jobs in self._groups.items():
            paths = tuple(
                dict.fromkeys(job.options.environment.ffmpeg_path for job in jobs)
            )
            pending.put((video, paths))

        def probe() -> None:
            while not self._stop.is_set():
                try:
                    video, paths = pending.get_nowait()
                except Empty:
                    return
                tracks = None
                for ffmpeg_path in paths:
                    with suppress(Exception):
                        tracks = read(video, ffmpeg_path)
                    if tracks is not None or self._stop.is_set():
                        break
                if not self._stop.is_set():
                    with suppress(RuntimeError):
                        self._track_read.emit(video, tracks)

        for _ in range(min(4, len(self._groups))):
            threading.Thread(
                target=probe, daemon=True, name="subsyncr-reference-review"
            ).start()

    def _receive_tracks(self, video: Path, tracks: list[Track] | None) -> None:
        if self._stop.is_set():
            return
        self._found[video] = tracks
        self._show_progress(len(self._found))
        if len(self._found) == len(self._groups):
            self._populate()

    @staticmethod
    def _compatible(jobs: list[SyncJob], track: ReferenceTrack) -> bool:
        return all(can_choose_reference(job, track) for job in jobs)

    def _populate(self) -> None:
        found = self._found
        audio = ReferenceTrack.audio(chosen=True)
        self.batch.addItems(["Current choices", "Automatic"])
        self._choices = [None, None]
        if all(self._compatible(group, audio) for group in self._groups.values()):
            self.batch.addItem("Audio")
            self._choices.append(audio)
        by_video = [found[video] or [] for video in self._groups]
        for choice in reference.available_languages(by_video):
            coverage = sum(
                self._shared_pick(video, choice) is not None for video in self._groups
            )
            if coverage:
                self.batch.addItem(
                    f"{choice.label} · {coverage} of {len(found)} videos"
                )
                self._choices.append(choice)
        for row, (video, group) in enumerate(self._groups.items()):
            control = QComboBox(self.table)
            control.setAccessibleName(f"Override for {video.name}")
            control.addItems(["Use batch reference", "Automatic"])
            if self._compatible(group, audio):
                control.addItem("Audio", audio)
            tracks = found[video] or []
            for track in tracks:
                if not any(reference.usable(track, engine) for engine in EngineId):
                    continue
                pick = reference.from_track(track, chosen=True)
                if self._compatible(group, pick):
                    control.addItem(_label(pick, tracks), pick)
            control.currentIndexChanged.connect(self._update_preview)
            self._controls.append(control)
            self.table.setCellWidget(row, 2, control)
        self.batch.setEnabled(True)
        if not any(
            job.reference_track and job.reference_track.chosen
            for jobs in self._groups.values()
            for job in jobs
        ):
            self.batch.setCurrentIndex(1)
        self.batch.currentIndexChanged.connect(self._change_batch)
        self._update_preview()

    def _shared_pick(
        self, video: Path, choice: reference.LanguageChoice
    ) -> ReferenceTrack | None:
        pick = choice.in_video(self._found[video] or [])
        return pick if pick and self._compatible(self._groups[video], pick) else None

    def _change_batch(self) -> None:
        for control in self._controls:
            control.blockSignals(True)
            control.setCurrentIndex(0)
            control.blockSignals(False)
        self._update_preview()

    def _automatic(self, job: SyncJob, tracks: list[Track] | None) -> tuple[str, bool]:
        engine = first_capable(replace(job, reference_track=None)) or job.options.engine
        if engine is EngineId.LAPSE:
            return "Automatic · lapse decides", False
        if engine is EngineId.AUTOSUBSYNC:
            return "Audio · autosubsync uses audio", True
        if tracks is None:
            return "Automatic · could not read tracks; may use audio", True
        pick = reference.choose(tracks, job.options, job.language, engine=engine)
        if pick is None:
            return (
                f"Automatic · configured stream {job.options.ffsubsync.pgs_ref_stream}",
                False,
            )
        if pick.kind is ReferenceKind.AUDIO:
            return f"Audio · {self._audio_reason(job, tracks, engine)}", True
        if pick.kind is ReferenceKind.PGS and not any(
            track.index == pick.index
            and reference.usable(track, EngineId.FFSUBSYNC)
            and not track.is_text
            for track in tracks
        ):
            return f"Automatic · configured s:{pick.index} unavailable as PGS", True
        label = f"Automatic · {_label(pick, tracks)}"
        candidates = reference.automatic_candidates(
            tracks, job.options, job.language, engine
        )
        selected = next(
            (track for track in candidates if track.index == pick.index), None
        )
        alternatives = [
            track
            for track in candidates
            if track.index != pick.index
            and (canonical(track.language) or track.language)
            == (canonical(pick.language) or pick.language)
        ]
        if selected is not None and alternatives:
            reason = reference.automatic_pick_reason(
                selected, alternatives, job.language
            )
            return f"{label}\n{len(alternatives)} other full tracks · {reason}", True
        return label, False

    @staticmethod
    def _audio_reason(job: SyncJob, tracks: list[Track], engine: EngineId) -> str:
        if not tracks:
            return "no embedded subtitle tracks"
        wanted = canonical(job.language or "")
        matching = [
            track
            for track in tracks
            if not track.is_partial
            and (not wanted or canonical(track.language) == wanted)
        ]
        if not job.options.extract_embedded and any(t.is_text for t in matching):
            return "embedded text is off"
        if (
            not job.options.ffsubsync.pgs_ref_stream.strip()
            and engine is EngineId.FFSUBSYNC
            and any(reference.usable(t, engine) and not t.is_text for t in matching)
        ):
            return "PGS is off"
        return (
            f"no usable full track for {wanted}" if wanted else "no usable full track"
        )

    def _update_preview(self) -> None:
        self._picks.clear()
        self.preview.clear()
        unresolved = 0
        warnings = 0
        batch_index = self.batch.currentIndex()
        choice = self._choices[batch_index]
        for row, (video, jobs) in enumerate(self._groups.items()):
            control = self._controls[row]
            tracks = self._found[video]
            if control.currentIndex() > 0:
                pick = control.currentData()
            elif isinstance(choice, reference.LanguageChoice):
                pick = self._shared_pick(video, choice)
                if pick is None:
                    unresolved += 1
                    reason = (
                        "could not read tracks"
                        if tracks is None
                        else "no usable full track"
                    )
                    self._cell(row, 1, f"Choose a reference · {reason}", warning=True)
                    continue
            else:
                pick = choice
            labels: dict[str, list[str]] = {}
            warning = False
            for job in jobs:
                selected = pick
                if control.currentIndex() == 0 and batch_index == 0:
                    old = job.reference_track
                    selected = old if old and old.chosen else None
                label, needs_review = (
                    (_label(selected, tracks or []), False)
                    if selected
                    else self._automatic(job, tracks)
                )
                warning |= needs_review
                self._picks[job.id] = selected
                self.preview[job.id] = label
                labels.setdefault(label, []).append(job.subtitle_path.name)
            detail = "\n".join(
                f"{label} · {', '.join(names)}" for label, names in labels.items()
            )
            warnings += warning
            self._cell(row, 1, "\n".join(labels), detail, warning=warning)
        failed = sum(tracks is None for tracks in self._found.values())
        parts = [
            f"{unresolved} videos need a reference"
            if unresolved
            else "References ready"
        ]
        if warnings:
            parts.append(f"{warnings} videos with reference warnings")
        if failed:
            parts.append(f"{failed} videos could not be read")
        self.status.setText(" · ".join(parts))
        self.table.resizeRowsToContents()
        self.apply_button.setEnabled(not unresolved)

    def picks(self) -> dict[str, ReferenceTrack | None]:
        return dict(self._picks)
