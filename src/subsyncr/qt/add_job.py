"""Pair one reference with subtitles chosen by hand, without a folder scan."""

from __future__ import annotations

from contextlib import suppress
from pathlib import Path
import threading

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from subsyncr.core.engine import (
    existing_output_problem,
    first_capable,
    requires_ffmpeg,
    routing_notice,
)
from subsyncr.core.engines import EngineId
from subsyncr.core.ffmpeg import probe
from subsyncr.core.matcher import extract_identifier, identifier_conflict
from subsyncr.core.models import (
    SyncJob,
    SyncOptions,
    default_output_for,
    resolve_output,
)
from subsyncr.core.nearby import nearby_subtitles
from subsyncr.core.output import PathIdentities
from subsyncr.core.planner import build_job
from subsyncr.core.scanner import (
    MEDIA_EXTENSIONS,
    SUBTITLE_EXTENSIONS,
    SUBTITLE_REFERENCE_EXTENSIONS,
)
from subsyncr.qt import recent
from subsyncr.qt.sizing import SIZE_ADD_JOB, SPACING
from subsyncr.qt.widgets import (
    MEDIA_FILTER,
    EngineCombo,
    PathField,
    SubtitleList,
    local_paths,
)

# The .sub format is read but never written back: resolve_output redirects it,
# whichever engine runs.
_SUB_FORMAT_NOTE = "The .sub format cannot be written; the output will be .srt."


# Typing a path changes the reference on every key; wait for a pause.
_SUGGEST_DELAY_MS = 300


class AddJobDialog(QDialog):
    _nearby_found = Signal(str, object)

    def __init__(
        self,
        options: SyncOptions,
        *,
        output_suffix: str = ".synced",
        fast_mode: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Add job")
        self.resize(*SIZE_ADD_JOB)
        self._options = options
        self._output_suffix = output_suffix
        self._output_edited = False

        self.engine = EngineCombo(options.engine, self)
        self.engine.setToolTip(
            "The engine this job runs with. The fallback chain from Settings "
            "still applies if it fails."
        )
        self.engine.currentIndexChanged.connect(self._validate)

        self.reference = PathField(
            file_filter=MEDIA_FILTER,
            caption="Select the reference",
            on_change=self._reference_changed,
            parent=self,
        )
        self.subtitles = SubtitleList(on_change=self._files_changed, parent=self)
        self._nearby: list[Path] = []
        self.suggest = QPushButton(self)
        self.suggest.clicked.connect(self._add_nearby)
        self.suggest.hide()
        self._suggest_timer = QTimer(self)
        self._suggest_timer.setSingleShot(True)
        self._suggest_timer.setInterval(_SUGGEST_DELAY_MS)
        self._suggest_timer.timeout.connect(self._look_nearby)
        self._nearby_found.connect(self._show_nearby)
        self.finished.connect(lambda _: self._suggest_timer.stop())
        self.output = QLineEdit(self)
        self.output.textEdited.connect(self._mark_output_edited)
        self.output.textChanged.connect(self._validate)
        self.overwrite = QCheckBox("Write over the input subtitle", self)
        self.overwrite.setChecked(options.files.overwrite_input)
        self.overwrite.toggled.connect(self._validate)
        self.backup = QCheckBox("Keep a .bak copy of the original", self)
        self.backup.setChecked(options.files.backup_before_overwrite)
        self.backup.setEnabled(self.overwrite.isChecked())
        self.overwrite.toggled.connect(self.backup.setEnabled)
        self.replace = QCheckBox("Allow replacing an existing output", self)
        self.replace.setChecked(options.files.replace_output)
        self.replace.toggled.connect(self._validate)
        self.fast_mode = QCheckBox(
            "Fast mode - sample the audio instead of reading the whole file", self
        )
        self.fast_mode.setChecked(fast_mode)
        self.fast_mode.setToolTip(
            "Samples short audio segments when ffsubsync runs, including as a "
            "fallback. Adjust the segment count in Settings > ffsubsync."
        )
        self.hint = QLabel(self)
        self.hint.setTextFormat(Qt.TextFormat.PlainText)
        self.hint.setWordWrap(True)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        buttons.accepted.connect(self._accept_job)
        buttons.rejected.connect(self.reject)
        self._ok = buttons.button(QDialogButtonBox.StandardButton.Ok)

        # A line edit would paste a dropped file in as a URL; refusing the drop
        # there lets it reach the dialog, which knows what to do with it.
        self.reference.edit.setAcceptDrops(False)
        self.output.setAcceptDrops(False)
        self.setAcceptDrops(True)

        form = QFormLayout()
        form.addRow("Reference", self.reference)
        form.addRow("Subtitles", self.subtitles)
        form.addRow("", self.suggest)
        form.addRow("Engine", self.engine)
        form.addRow("Output", self.output)
        form.addRow("", self.overwrite)
        form.addRow("", self.backup)
        form.addRow("", self.replace)
        form.addRow("", self.fast_mode)

        layout = QVBoxLayout(self)
        layout.setSpacing(SPACING)
        layout.addLayout(form)
        layout.addWidget(self.hint)
        layout.addStretch(1)
        layout.addWidget(buttons)
        self._validate()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        files = [path for path in local_paths(event.mimeData()) if path.is_file()]
        media = [path for path in files if path.suffix.casefold() in MEDIA_EXTENSIONS]
        subtitles = [
            path for path in files if path.suffix.casefold() in SUBTITLE_EXTENSIONS
        ]
        if not media and not subtitles:
            return
        event.acceptProposedAction()
        recent.remember(files[0])
        if media:
            self.reference.set_text(str(media[0]))
        self.subtitles.add_paths(subtitles)

    @Slot()
    def _mark_output_edited(self) -> None:
        self._output_edited = True

    @Slot()
    def _reference_changed(self) -> None:
        self._nearby = []
        self._suggest_timer.start()
        self._files_changed()

    @Slot()
    def _look_nearby(self) -> None:
        """Look for the video's subtitles on a thread: it may be on a slow share."""
        text = self.reference.text()
        video = Path(text)
        suffix = self._output_suffix
        if video.suffix.casefold() not in MEDIA_EXTENSIONS:
            return

        def work() -> None:
            found: list[Path] = []
            # Only a suggestion, so an unreadable folder just offers nothing.
            with suppress(OSError):
                if video.is_file():
                    found = nearby_subtitles(video, output_suffix=suffix)
            # The dialog may have gone while this was reading.
            with suppress(RuntimeError):
                self._nearby_found.emit(text, found)

        threading.Thread(target=work, daemon=True, name="subsyncr-nearby").start()

    @Slot(str, object)
    def _show_nearby(self, reference: str, found: list[Path]) -> None:
        if reference != self.reference.text():
            return  # An answer about a video since replaced.
        self._nearby = found
        self._update_suggestion()

    def _update_suggestion(self) -> None:
        listed = set(self.subtitles.paths())
        fresh = [path for path in self._nearby if path not in listed]
        count = len(fresh)
        noun = "subtitle" if count == 1 else "subtitles"
        self.suggest.setText(f"Add {count} matching {noun} found near this video")
        self.suggest.setToolTip("\n".join(str(path) for path in fresh))
        self.suggest.setVisible(bool(fresh))

    @Slot()
    def _add_nearby(self) -> None:
        self.subtitles.add_paths(self._nearby)

    @Slot()
    def _files_changed(self) -> None:
        self._update_suggestion()
        subtitles = self.subtitles.paths()
        if len(subtitles) > 1:
            # One name cannot serve several files, so a typed one is dropped.
            self._output_edited = False
        # Keep the suggested output in step with the files until the user
        # takes it over.
        if not self._output_edited:
            suggested = (
                str(self._suggested_output(subtitles[0])) if len(subtitles) == 1 else ""
            )
            # _validate runs below; the text change need not run it as well.
            with QSignalBlocker(self.output):
                self.output.setText(suggested)
        self.output.setPlaceholderText(
            "Named automatically for each subtitle" if len(subtitles) > 1 else ""
        )
        self._validate()

    def _suggested_output(self, subtitle: Path) -> Path:
        if not self.reference.text():
            return default_output_for(subtitle, self._output_suffix)
        # With overwriting on, this is the name unticking it would use.
        files = self._options.copy().files
        files.overwrite_input = False
        return resolve_output(
            Path(self.reference.text()), subtitle, files, self._output_suffix
        )

    def _options_for_engine(self) -> SyncOptions:
        return self._options.with_engine(self.engine.engine())

    def _fast_mode_available(self) -> bool:
        options = self._options_for_engine()
        return (
            options.engine == EngineId.FFSUBSYNC
            or EngineId.FFSUBSYNC in options.fallback_chain
        )

    @Slot()
    def _validate(self) -> None:
        reference = Path(self.reference.text()) if self.reference.text() else None
        subtitles = self.subtitles.paths()
        several = len(subtitles) > 1
        overwrite = self.overwrite.isChecked()
        self.output.setEnabled(not overwrite and not several)
        self.fast_mode.setEnabled(
            self._fast_mode_available()
            and (
                reference is None
                or reference.suffix.lower() not in SUBTITLE_REFERENCE_EXTENSIONS
            )
        )
        problems: list[str] = []
        # Advice, not obstacles: the jobs still run.
        notes: list[str] = []
        if reference is None or not reference.is_file():
            problems.append("Choose an existing reference file.")
        if not subtitles:
            problems.append("Choose at least one subtitle.")
        missing = [
            f"Subtitle file is missing: {path}."
            for path in subtitles
            if not path.is_file()
        ]
        problems += self._shortened(missing)
        if len(subtitles) == 1 and not overwrite and not self.output.text().strip():
            problems.append("Choose an output path.")
        if any(path.suffix.casefold() == ".sub" for path in subtitles):
            # They just land as .srt.
            notes.append(_SUB_FORMAT_NOTE)
        if reference is not None:
            jobs = self.jobs()
            self.subtitles.set_outputs(job.effective_output for job in jobs)
            if not problems:
                found, advice = self._review(jobs)
                problems += self._shortened(found)
                notes += advice
        self.hint.setText(" ".join(problems + notes))
        self._ok.setText(f"Queue {len(subtitles)} jobs" if several else "OK")
        self._ok.setEnabled(not problems)

    @staticmethod
    def _shortened(problems: list[str]) -> list[str]:
        """The first problem and a count, so a long list cannot flood the hint."""
        if len(problems) < 2:
            return problems
        return [f"{problems[0]} (and {len(problems) - 1} more)"]

    @staticmethod
    def _review(jobs: list[SyncJob]) -> tuple[list[str], list[str]]:
        """What stops these jobs, at most one reason each, and what is worth noting."""
        several = len(jobs) > 1
        problems: list[str] = []
        # Keyed by text: what holds for every subtitle is said once.
        notes: dict[str, None] = {}
        identities = PathIdentities()
        for job in jobs:
            expected = extract_identifier(job.reference_path.stem)
            actual = extract_identifier(job.subtitle_path.stem)
            if identifier_conflict(expected, actual):
                notes[
                    f"Check {job.subtitle_path.name}: it looks like a different "
                    "episode or date."
                ] = None
            engine = first_capable(job)
            notice = routing_notice(job)
            if engine is None:
                problems.append(
                    f"{job.subtitle_path.name}: {notice}" if several else notice
                )
                continue
            if notice:
                notes[notice] = None
            if requires_ffmpeg(job, engine):
                tools = probe(job.options.environment.ffmpeg_path)
                if not tools.ready:
                    notes[f"{tools.message}. Set the FFmpeg folder in Settings."] = None
                elif not tools.has_ffprobe:
                    notes[
                        "ffprobe is missing. Track detection and progress "
                        "may be limited."
                    ] = None
            output = job.effective_output
            if problem := existing_output_problem(job):
                remedy = (
                    "Remove that subtitle or allow replacing it."
                    if several
                    else "Choose another output or allow replacing it."
                )
                problems.append(f"{problem}. {remedy}")
            elif identities.same(output, job.reference_path):
                problems.append(f"Output would overwrite the reference: {output}.")
            elif not job.options.files.overwrite_input and identities.same(
                output, job.subtitle_path
            ):
                problems.append(f"Output is the input subtitle: {output}.")
            elif any(
                identities.same(output, path)
                for other in jobs
                if other is not job
                for path in (other.effective_output, other.subtitle_path)
            ):
                problems.append(
                    f"{job.subtitle_path.name} would write to a file another "
                    f"selected subtitle uses: {output}. Remove one, or queue it "
                    "separately with its own output name."
                )
        return problems, list(notes)

    @Slot()
    def _accept_job(self) -> None:
        self._validate()
        if self._ok.isEnabled():
            self.accept()

    def jobs(self) -> list[SyncJob]:
        """One job per subtitle, all against the same reference."""
        reference = Path(self.reference.text())
        options = self._options_for_engine()
        options.files.overwrite_input = self.overwrite.isChecked()
        options.files.backup_before_overwrite = self.backup.isChecked()
        options.files.replace_output = self.replace.isChecked()
        options.ffsubsync.multi_segment_sync = (
            self.fast_mode.isEnabled() and self.fast_mode.isChecked()
        )
        jobs = [
            build_job(reference, subtitle, options, output_suffix=self._output_suffix)
            for subtitle in self.subtitles.paths()
        ]
        typed = self.output.text().strip()
        if len(jobs) == 1 and typed and not options.files.overwrite_input:
            jobs[0].output_path = Path(typed)
        return jobs
