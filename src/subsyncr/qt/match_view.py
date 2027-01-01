"""Scan two folders, review every proposed pairing, then queue them.

Review is the point of this dialog. Nothing is queued that the user has not
had a chance to see, correct, or exclude.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QEvent, Qt, Signal, Slot
from PySide6.QtGui import QBrush, QDragEnterEvent, QDragMoveEvent, QDropEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from subsyncr.core import engines
from subsyncr.core.engine import (
    capability_problem,
    existing_output_problem,
    first_capable,
    requires_ffmpeg,
)
from subsyncr.core.engines import EngineId
from subsyncr.core.ffmpeg import probe
from subsyncr.core.language import parse_subtitle_tags
from subsyncr.core.matcher import (
    DEFAULT_THRESHOLD,
    MatchPlan,
    propose_matches,
    rank_subtitles,
)
from subsyncr.core.models import MatchMethod, ReferenceTrack, SyncJob, SyncOptions
from subsyncr.core.planner import build_job, group_key_for
from subsyncr.core.reference import TrackProbe
from subsyncr.core.scanner import (
    SUBTITLE_EXTENSIONS,
    needs_ffmpeg,
    scan_references,
    scan_subtitles,
)
from subsyncr.qt import recent
from subsyncr.qt.icons import Icon
from subsyncr.qt.palette import ambiguous_color, unmatched_color
from subsyncr.qt.reference_view import ReferenceDialog, TrackReader
from subsyncr.qt.sizing import SIZE_ASSIGN, SIZE_MATCH, SPACING
from subsyncr.qt.theme import ThemeManager
from subsyncr.qt.widgets import (
    SUBTITLE_FILTER,
    EngineCombo,
    PathField,
    enable_row_stripes,
    local_paths,
    run_off_thread,
)

COLUMN_INCLUDE = 0
COLUMN_VIDEO = 1
COLUMN_SUBTITLE = 2
COLUMN_LANGUAGE = 3
COLUMN_METHOD = 4
COLUMN_CONFIDENCE = 5
COLUMN_NOTES = 6
COLUMN_TRACK = 7


def _plan(references: list[Path], subtitles: list[Path], threshold: float) -> MatchPlan:
    """Pair the files up. Pure, so it can run off the GUI thread."""
    # A file cannot be its own reference, which is easy to hit when the
    # references are subtitles from the same folder.
    chosen = set(references)
    subtitles = [path for path in subtitles if path not in chosen]
    return propose_matches(references, subtitles, threshold=threshold)


@dataclass
class _Row:
    video: Path
    subtitle: Path | None
    language: str | None
    method: MatchMethod
    confidence: float
    reasons: tuple[str, ...] = ()
    include: bool = True
    existing_output: Path | None = None

    @property
    def ambiguous(self) -> bool:
        return self.method is MatchMethod.CONFLICT or any(
            "runner-up" in reason for reason in self.reasons
        )


class _ReviewTable(QTableWidget):
    """A table whose rows accept dropped subtitle files."""

    subtitles_dropped = Signal(int, object)

    def __init__(self, columns: int, parent: QWidget) -> None:
        super().__init__(0, columns, parent)
        self.setAcceptDrops(True)
        self.viewport().setAcceptDrops(True)

    @staticmethod
    def _subtitles(event: QDropEvent) -> list[Path]:
        return [
            path
            for path in local_paths(event.mimeData())
            if path.suffix.casefold() in SUBTITLE_EXTENSIONS
        ]

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if self._subtitles(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        row = self.rowAt(event.position().toPoint().y())
        if row < 0 or not self._subtitles(event):
            event.ignore()
            return
        # Selecting the row shows which video the files will land on.
        self.selectRow(row)
        event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        row = self.rowAt(event.position().toPoint().y())
        subtitles = self._subtitles(event)
        if row < 0 or not subtitles:
            event.ignore()
            return
        event.acceptProposedAction()
        self.subtitles_dropped.emit(row, subtitles)


class AssignDialog(QDialog):
    """Pick from the scanned subtitles that no video has claimed."""

    def __init__(
        self, video: Path, subtitles: Sequence[Path], parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Assign unmatched subtitles")
        self.resize(*SIZE_ASSIGN)
        self._paths = rank_subtitles(video, subtitles)
        label = QLabel(f"Subtitles for {video.name}, most similar first:", self)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        self.list = QListWidget(self)
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        for path in self._paths:
            # The folder is often the only thing telling two of these apart.
            item = QListWidgetItem(str(Path(path.parent.name) / path.name))
            item.setToolTip(str(path))
            self.list.addItem(item)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self._ok = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self._ok.setText("Assign")
        self._ok.setEnabled(False)
        self.list.itemSelectionChanged.connect(
            lambda: self._ok.setEnabled(bool(self.list.selectedIndexes()))
        )
        self.list.itemDoubleClicked.connect(self.accept)
        layout = QVBoxLayout(self)
        layout.setSpacing(SPACING)
        layout.addWidget(label)
        layout.addWidget(self.list, 1)
        layout.addWidget(buttons)

    def chosen(self) -> list[Path]:
        rows = sorted(index.row() for index in self.list.selectedIndexes())
        return [self._paths[row] for row in rows]


class BatchMatchDialog(QDialog):
    def __init__(
        self,
        options: SyncOptions,
        *,
        threshold: float = DEFAULT_THRESHOLD,
        recursive: bool = True,
        fast_mode: bool = False,
        output_suffix: str = ".synced",
        video_folder: str = "",
        subtitle_folder: str = "",
        read_tracks: TrackReader | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Match folders")
        self.resize(*SIZE_MATCH)
        self._options = options
        self._output_suffix = output_suffix
        self._rows: list[_Row] = []
        self._scanned: list[Path] = []
        self._read_tracks = read_tracks or TrackProbe().tracks
        self._references: dict[
            tuple[Path, Path], tuple[ReferenceTrack | None, str]
        ] = {}
        self._extra_note = ""

        self.video_folder = PathField(caption="Select the video folder", parent=self)
        self.video_folder.set_text(video_folder)
        self.subtitle_folder = PathField(
            caption="Select the subtitle folder", parent=self
        )
        self.subtitle_folder.set_text(subtitle_folder)
        self.recursive = QCheckBox("Include subfolders", self)
        self.recursive.setChecked(recursive)
        self.subtitle_reference = QCheckBox("References are subtitles, not video", self)
        self.subtitle_reference.setToolTip(
            "Align subtitles against a known-good subtitle instead of against "
            "audio. This needs no ffmpeg and takes about a tenth of a second "
            "per file."
        )
        self.engine = EngineCombo(options.engine, self)
        self.engine.setToolTip(
            "The engine this batch runs with. The fallback chain from Settings "
            "still applies to any job it fails."
        )
        self.fast_mode = QCheckBox(
            "Fast mode - sample the audio instead of reading the whole file", self
        )
        self.subtitle_reference.toggled.connect(self._update_fast_mode_enabled)
        self.engine.currentIndexChanged.connect(self._update_fast_mode_enabled)
        self.fast_mode.setChecked(fast_mode)
        self.fast_mode.setToolTip(
            "Samples short audio segments when ffsubsync runs, including as a "
            "fallback. Adjust the segment count in Settings > ffsubsync."
        )
        self._update_fast_mode_enabled()
        self.threshold = QDoubleSpinBox(self)
        self.threshold.setRange(0.0, 100.0)
        self.threshold.setSuffix(" %")
        self.threshold.setValue(threshold)
        self.threshold.setToolTip(
            "Fuzzy name similarity a pairing must reach before it is proposed."
        )
        scan_button = QPushButton("Scan", self)
        scan_button.setDefault(True)
        scan_button.clicked.connect(self.scan)
        self._theme = ThemeManager.for_app()
        if self._theme is not None:
            self._theme.register(scan_button, Icon.SCAN)
            # Brushes are baked into the items, so they cannot follow the
            # palette on their own the way the queue table's do.
            self._theme.changed.connect(self._recolor_rows)

        form = QFormLayout()
        form.addRow("Video folder", self.video_folder)
        form.addRow("Subtitle folder", self.subtitle_folder)
        form.addRow("", self.recursive)
        form.addRow("", self.subtitle_reference)
        form.addRow("Engine", self.engine)
        form.addRow("", self.fast_mode)
        form.addRow("Similarity threshold", self.threshold)
        source_box = QGroupBox("Source", self)
        source_layout = QVBoxLayout(source_box)
        source_layout.addLayout(form)
        scan_row = QHBoxLayout()
        scan_row.addStretch(1)
        scan_row.addWidget(scan_button)
        source_layout.addLayout(scan_row)

        self.table = _ReviewTable(8, self)
        self.table.subtitles_dropped.connect(self._pair_dropped)
        self.table.setHorizontalHeaderLabels(
            (
                "Queue",
                "Video",
                "Subtitle",
                "Language",
                "Method",
                "Match",
                "Notes",
                "Reference track",
            )
        )
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        enable_row_stripes(self.table)
        self.table.verticalHeader().setVisible(False)
        self.table.itemChanged.connect(self._item_changed)
        self.table.doubleClicked.connect(self._choose_for_current)
        header = self.table.horizontalHeader()
        for column in (
            COLUMN_INCLUDE,
            COLUMN_LANGUAGE,
            COLUMN_METHOD,
            COLUMN_CONFIDENCE,
        ):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        for column in (COLUMN_VIDEO, COLUMN_SUBTITLE, COLUMN_NOTES, COLUMN_TRACK):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)

        self._choose_button = QPushButton("Choose subtitles...", self)
        self._choose_button.clicked.connect(self._choose_for_current)
        self._choose_button.setToolTip(
            "Browse for one or more subtitles for the selected video. You can "
            "also drop files onto its row."
        )
        self._assign_button = QPushButton("Assign unmatched...", self)
        self._assign_button.setToolTip(
            "Give the selected video scanned subtitles that matched nothing"
        )
        self._assign_button.clicked.connect(self._assign_unmatched)
        self._clear_button = QPushButton("Clear pairing", self)
        self._clear_button.clicked.connect(self._clear_selected)
        if self._theme is not None:
            self._theme.register(self._choose_button, Icon.CHOOSE)
            self._theme.register(self._clear_button, Icon.CLEAR)
        self._include_all_button = QPushButton("Queue all matched", self)
        self._include_all_button.clicked.connect(lambda: self._set_include_all(True))
        self._exclude_all_button = QPushButton("Queue none", self)
        self._exclude_all_button.clicked.connect(lambda: self._set_include_all(False))
        self._reference_button = QPushButton("Review reference tracks…", self)
        self._reference_button.setEnabled(False)
        self._reference_button.clicked.connect(self._review_references)

        actions = QHBoxLayout()
        for button in (
            self._choose_button,
            self._assign_button,
            self._clear_button,
            self._include_all_button,
            self._exclude_all_button,
            self._reference_button,
        ):
            actions.addWidget(button)
        actions.addStretch(1)
        self.table.itemSelectionChanged.connect(self._update_row_actions)

        self.summary = QLabel("Choose folders and scan.", self)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setWordWrap(True)
        self.review_filter = QPushButton("Review uncertain matches", self)
        self.review_filter.setCheckable(True)
        self.review_filter.setEnabled(False)
        self.review_filter.toggled.connect(self._filter_changed)
        summary_row = QHBoxLayout()
        summary_row.addWidget(self.summary, 1)
        summary_row.addWidget(self.review_filter)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        buttons.accepted.connect(self._accept_review)
        buttons.rejected.connect(self.reject)
        self._ok_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self._ok_button.setText("Add to queue")
        self._ok_button.setEnabled(False)

        layout = QVBoxLayout(self)
        layout.setSpacing(SPACING)
        layout.addWidget(source_box)
        layout.addWidget(self.table, 1)
        layout.addLayout(actions)
        layout.addLayout(summary_row)
        layout.addWidget(buttons)
        self._update_row_actions()
        # Connected last: the summary reads the table and the OK button.
        self.engine.currentIndexChanged.connect(self._engine_changed)
        self.video_folder.edit.textChanged.connect(self._invalidate_scan)
        self.subtitle_folder.edit.textChanged.connect(self._invalidate_scan)
        self.recursive.toggled.connect(self._invalidate_scan)
        self.subtitle_reference.toggled.connect(self._invalidate_scan)
        self.threshold.valueChanged.connect(self._invalidate_scan)

    def _options_for_engine(self) -> SyncOptions:
        return self._options.with_engine(self.engine.engine())

    @Slot()
    def _update_fast_mode_enabled(self) -> None:
        options = self._options_for_engine()
        available = (
            options.engine == EngineId.FFSUBSYNC
            or EngineId.FFSUBSYNC in options.fallback_chain
        )
        self.fast_mode.setEnabled(available and not self.subtitle_reference.isChecked())

    @Slot()
    def _update_row_actions(self) -> None:
        rows = [index for index in self._current_rows() if index < len(self._rows)]
        self._choose_button.setEnabled(len(rows) == 1)
        self._assign_button.setEnabled(len(rows) == 1 and bool(self._unmatched()))
        self._clear_button.setEnabled(
            any(self._rows[index].subtitle is not None for index in rows)
        )
        self._include_all_button.setEnabled(
            any(row.subtitle is not None and not row.include for row in self._rows)
        )
        self._exclude_all_button.setEnabled(any(row.include for row in self._rows))

    # -- scanning --------------------------------------------------------

    @Slot()
    def _invalidate_scan(self) -> None:
        self._rows.clear()
        self._scanned.clear()
        self._references.clear()
        self._extra_note = ""
        self.table.setRowCount(0)
        self._update_summary()
        self.summary.setText("Scan to review pairings for these inputs.")

    @Slot()
    def scan(self) -> None:
        self._invalidate_scan()
        video_dir = Path(self.video_folder.text()) if self.video_folder.text() else None
        subtitle_text = self.subtitle_folder.text()
        if video_dir is None or not video_dir.is_dir():
            QMessageBox.warning(self, "Scan", "Choose a video folder first.")
            return
        # An empty subtitle folder means "same place as the video files", which
        # is the common layout.
        subtitle_dir = Path(subtitle_text) if subtitle_text else video_dir
        if not subtitle_dir.is_dir():
            QMessageBox.warning(self, "Scan", "The subtitle folder does not exist.")
            return

        recursive = self.recursive.isChecked()
        subtitle_reference = self.subtitle_reference.isChecked()
        threshold = self.threshold.value()
        output_suffix = self._output_suffix

        def work() -> MatchPlan | None:
            videos = scan_references(
                video_dir,
                subtitles_as_reference=subtitle_reference,
                recursive=recursive,
                output_suffix=output_suffix,
            )
            if not videos:
                return None
            subtitles = scan_subtitles(
                subtitle_dir, recursive=recursive, output_suffix=output_suffix
            )
            return _plan(videos, subtitles, threshold)

        # A recursive walk of a share, then matching every file against every
        # other, is seconds of work: off the GUI thread, so the window paints.
        self.summary.setText("Scanning...")
        plan = run_off_thread(work)
        if plan is None:
            kind = "subtitle" if subtitle_reference else "video"
            message = f"No {kind} references found."
            self.summary.setText(message)
            QMessageBox.information(self, "Scan", message)
            return
        self._show_plan(plan)

    def load_files(self, references: list[Path], subtitles: list[Path]) -> None:
        """Populate the review grid from an explicit set of files."""
        threshold = self.threshold.value()
        self._show_plan(run_off_thread(lambda: _plan(references, subtitles, threshold)))

    def _show_plan(self, plan: MatchPlan) -> None:
        self._rows = [
            _Row(
                video=match.video,
                subtitle=match.subtitle,
                language=match.language,
                method=match.method,
                confidence=match.confidence,
                reasons=match.reasons,
                include=match.matched,
            )
            for match in plan.matches
        ]
        paired = [match.subtitle for match in plan.matches if match.subtitle]
        self._scanned = list(dict.fromkeys((*paired, *plan.unmatched_subtitles)))
        self._populate()
        self._extra_note = ""
        self._update_summary()

    def _unmatched(self) -> list[Path]:
        """Scanned subtitles no row uses, including any the user has cleared."""
        used = {row.subtitle for row in self._rows}
        return [path for path in self._scanned if path not in used]

    def _populate(self) -> None:
        self.table.blockSignals(True)
        self.table.setRowCount(len(self._rows))
        for index, row in enumerate(self._rows):
            check = QTableWidgetItem()
            check.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            check.setCheckState(
                Qt.CheckState.Checked if row.include else Qt.CheckState.Unchecked
            )
            self.table.setItem(index, COLUMN_INCLUDE, check)
            self._fill_row(index, row)
        self.table.blockSignals(False)

    def _fill_row(self, index: int, row: _Row) -> None:
        label = ""
        if row.subtitle is not None:
            if needs_ffmpeg(row.video):
                _, label = self._references.get(
                    (row.video, row.subtitle), (None, "Automatic")
                )
            else:
                label = "File"
        cells = {
            COLUMN_VIDEO: (row.video.name, str(row.video)),
            COLUMN_SUBTITLE: (
                row.subtitle.name if row.subtitle else "(no match)",
                str(row.subtitle) if row.subtitle else "",
            ),
            COLUMN_LANGUAGE: (row.language or "", ""),
            COLUMN_METHOD: (row.method.value, ""),
            COLUMN_CONFIDENCE: (
                f"{row.confidence:.0f}%" if row.subtitle else "-",
                "",
            ),
            COLUMN_NOTES: self._row_notes(row),
            COLUMN_TRACK: (label, label),
        }
        for column, (text, tooltip) in cells.items():
            item = QTableWidgetItem(text)
            item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            if tooltip:
                item.setToolTip(tooltip)
            if row.subtitle is None:
                item.setForeground(QBrush(unmatched_color(self.palette())))
            elif row.ambiguous:
                item.setForeground(QBrush(ambiguous_color(self.palette())))
            self.table.setItem(index, column, item)

    @staticmethod
    def _row_notes(row: _Row) -> tuple[str, str]:
        if row.existing_output is None:
            return "; ".join(row.reasons), "\n".join(row.reasons)
        return (
            "; ".join((f"Output exists: {row.existing_output.name}", *row.reasons)),
            "\n".join((f"Output already exists: {row.existing_output}", *row.reasons)),
        )

    @Slot()
    def _recolor_rows(self) -> None:
        for index, row in enumerate(self._rows):
            self._fill_row(index, row)

    def changeEvent(self, event: QEvent) -> None:
        # Covers a palette change that arrives without a scheme change, such
        # as the dialog being reparented.
        if event.type() is QEvent.Type.PaletteChange and self._rows:
            self._recolor_rows()
        super().changeEvent(event)

    # -- editing ---------------------------------------------------------

    @Slot()
    def _engine_changed(self) -> None:
        if self._references:
            self._references.clear()
            self._recolor_rows()
            self._extra_note = " · Engine changed. Review reference tracks again."
        self._update_summary()

    @Slot()
    def _review_references(self) -> None:
        jobs = [job for job in self.jobs() if needs_ffmpeg(job.reference_path)]
        if not jobs:
            return
        dialog = ReferenceDialog(jobs, self._read_tracks, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            picks = dialog.picks()
            for job in jobs:
                self._references[job.reference_path, job.subtitle_path] = (
                    picks[job.id],
                    dialog.preview[job.id],
                )
            self._recolor_rows()
            self._extra_note = ""
            self._update_summary()
        dialog.deleteLater()

    @Slot()
    def _item_changed(self, item: QTableWidgetItem) -> None:
        if item.column() != COLUMN_INCLUDE:
            return
        row = self._rows[item.row()]
        row.include = item.checkState() is Qt.CheckState.Checked
        self._update_summary()

    def _current_rows(self) -> list[int]:
        return sorted(
            {
                index.row()
                for index in self.table.selectedIndexes()
                if not self.table.isRowHidden(index.row())
            }
        )

    @Slot()
    def _filter_changed(self) -> None:
        self.table.clearSelection()
        self._apply_filter()
        self._update_row_actions()

    def _apply_filter(self) -> None:
        filtered = self.review_filter.isChecked()
        for index, row in enumerate(self._rows):
            self.table.setRowHidden(index, filtered and not row.ambiguous)
        count = sum(row.ambiguous for row in self._rows)
        self.review_filter.setText(
            "Show all matches" if filtered else f"Review uncertain matches ({count})"
        )

    def _single_row(self) -> int | None:
        rows = self._current_rows()
        if len(rows) == 1:
            return rows[0]
        QMessageBox.information(
            self, "Choose subtitles", "Select exactly one row first."
        )
        return None

    @Slot()
    def _choose_for_current(self) -> None:
        if (index := self._single_row()) is None:
            return
        row = self._rows[index]
        start = str(row.subtitle.parent if row.subtitle else row.video.parent)
        selected, _ = QFileDialog.getOpenFileNames(
            self, "Choose subtitles", start, SUBTITLE_FILTER
        )
        if not selected:
            return
        recent.remember(selected[0])
        self._pair(index, [Path(name) for name in selected], replace=True)

    @Slot()
    def _assign_unmatched(self) -> None:
        if (index := self._single_row()) is None:
            return
        dialog = AssignDialog(self._rows[index].video, self._unmatched(), self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._pair(index, dialog.chosen(), replace=False)
        dialog.deleteLater()

    @Slot(int, object)
    def _pair_dropped(self, index: int, subtitles: list[Path]) -> None:
        recent.remember(subtitles[0])
        self._pair(index, subtitles, replace=False)

    def _pair(self, index: int, chosen: list[Path], *, replace: bool) -> None:
        """Give a row's video these subtitles, adding a row for each extra one.

        ``replace`` lets the first take over the subtitle the row already has.
        """
        row = self._rows[index]
        elsewhere = {
            other.subtitle
            for position, other in enumerate(self._rows)
            if other.video == row.video and not (replace and position == index)
        }
        additions = [
            _Row(
                video=row.video,
                subtitle=path,
                language=parse_subtitle_tags(path).label or None,
                method=MatchMethod.MANUAL,
                confidence=100.0,
                reasons=("chosen by hand",),
            )
            for path in chosen
            if path not in elsewhere
        ]
        if not additions:
            return
        if replace or row.subtitle is None:
            if row.subtitle is not None and row.subtitle != additions[0].subtitle:
                self._references.pop((row.video, row.subtitle), None)
            self._rows[index : index + 1] = additions
        else:
            self._rows[index + 1 : index + 1] = additions
        self._populate()
        self._update_summary()
        self.table.selectRow(index)

    @Slot()
    def _clear_selected(self) -> None:
        for index in self._current_rows():
            row = self._rows[index]
            if row.subtitle is not None:
                self._references.pop((row.video, row.subtitle), None)
            row.subtitle = None
            row.language = None
            row.method = MatchMethod.UNMATCHED
            row.confidence = 0.0
            row.reasons = ("cleared by hand",)
            row.include = False
            self._refresh_row(index)
        self._update_summary()

    def _refresh_row(self, index: int) -> None:
        self.table.blockSignals(True)
        row = self._rows[index]
        check = self.table.item(index, COLUMN_INCLUDE)
        if check is not None:
            check.setCheckState(
                Qt.CheckState.Checked if row.include else Qt.CheckState.Unchecked
            )
        self._fill_row(index, row)
        self.table.blockSignals(False)

    def _set_include_all(self, include: bool) -> None:
        self.table.blockSignals(True)
        for index, row in enumerate(self._rows):
            row.include = (
                include
                and row.subtitle is not None
                and (row.include or row.method is not MatchMethod.CONFLICT)
            )
            check = self.table.item(index, COLUMN_INCLUDE)
            if check is not None:
                check.setCheckState(
                    Qt.CheckState.Checked if row.include else Qt.CheckState.Unchecked
                )
        self.table.blockSignals(False)
        self._update_summary()

    @Slot()
    def _update_summary(self) -> None:
        indexed = self._candidates()
        candidates = [job for _, job in indexed]
        capable = [
            (index, job, engine)
            for index, job in indexed
            if (engine := first_capable(job)) is not None
        ]
        queued = len(capable)
        rerouted = [job for job in candidates if capability_problem(job)]
        stranded = sum(1 for job in rerouted if first_capable(job) is None)
        unmatched = sum(1 for row in self._rows if row.subtitle is None)
        ambiguous = sum(
            1
            for row in self._rows
            if row.subtitle is not None
            and row.ambiguous
            and row.method is not MatchMethod.CONFLICT
        )
        conflicts = sum(row.method is MatchMethod.CONFLICT for row in self._rows)
        self.review_filter.setEnabled(bool(ambiguous or conflicts))
        if not (ambiguous or conflicts):
            self.review_filter.setChecked(False)
        self._apply_filter()
        parts = [f"{queued} of {len(self._rows)} pairings will be queued"]
        if unmatched:
            parts.append(f"{unmatched} videos unmatched")
        if ambiguous:
            parts.append(f"{ambiguous} need a second look")
        if conflicts:
            parts.append(f"{conflicts} episode or date conflicts")
        if leftover := len(self._unmatched()):
            parts.append(f"{leftover} subtitles matched nothing")
        engine = engines.get(self.engine.engine()).label
        if stranded:
            parts.append(f"{stranded} skipped: no engine can sync them")
        if len(rerouted) > stranded:
            parts.append(
                f"{len(rerouted) - stranded} will use a fallback: {engine} "
                "cannot handle them"
            )
        output_problems = {
            index: job.output_path
            for index, job, _ in capable
            if existing_output_problem(job)
        }
        self._update_output_notes(output_problems)
        if output_problems:
            parts[0] = f"{queued} of {len(self._rows)} pairings selected for queueing"
            instruction = (
                "Show all matches and uncheck the affected pairings."
                if self.review_filter.isChecked()
                else "See Notes and uncheck the affected pairings."
            )
            parts.append(f"{len(output_problems)} outputs already exist. {instruction}")
        media = next(
            (job for _, job, engine in capable if requires_ffmpeg(job, engine)), None
        )
        if media is not None:
            tools = probe(media.options.environment.ffmpeg_path)
            if not tools.ready:
                parts.append(f"{tools.message}. Set the FFmpeg folder in Settings.")
            elif not tools.has_ffprobe:
                parts.append(
                    "ffprobe is missing. Track detection and progress may be limited."
                )
        self.summary.setText("  -  ".join(parts) + self._extra_note)
        self._ok_button.setEnabled(queued > 0 and not output_problems)
        self._reference_button.setEnabled(
            any(
                needs_ffmpeg(job.reference_path) and first_capable(job) is not None
                for job in candidates
            )
        )
        self._update_row_actions()

    def _update_output_notes(self, problems: dict[int, Path]) -> None:
        self.table.blockSignals(True)
        for index, row in enumerate(self._rows):
            problem = problems.get(index)
            if row.existing_output != problem:
                row.existing_output = problem
                note = self.table.item(index, COLUMN_NOTES)
                if note is not None:
                    text, tooltip = self._row_notes(row)
                    note.setText(text)
                    note.setToolTip(tooltip)
        self.table.blockSignals(False)

    # -- result ----------------------------------------------------------

    @Slot()
    def _accept_review(self) -> None:
        self._update_summary()
        if self._ok_button.isEnabled():
            self.accept()

    def jobs(self) -> list[SyncJob]:
        """The pairings to queue, leaving out any that no engine can run."""
        return [job for _, job in self._candidates() if first_capable(job) is not None]

    def _candidates(self) -> list[tuple[int, SyncJob]]:
        # Fast mode is a per-batch decision, so it is applied here rather than
        # written back into the saved settings.
        fast = self.fast_mode.isEnabled() and self.fast_mode.isChecked()
        # with_engine returns a copy, so the fast-mode tweak below stays local.
        options = self._options_for_engine()
        if fast:
            options.ffsubsync.multi_segment_sync = True
        keys: dict[Path, str] = {}
        jobs: list[tuple[int, SyncJob]] = []
        for index, row in enumerate(self._rows):
            if not row.include or row.subtitle is None:
                continue
            key = keys.setdefault(row.video, group_key_for(row.video))
            job = build_job(
                row.video,
                row.subtitle,
                options,
                output_suffix=self._output_suffix,
                language=row.language,
                group_key=key,
            )
            job.reference_track, _ = self._references.get(
                (row.video, row.subtitle), (None, "")
            )
            jobs.append((index, job))
        return jobs
