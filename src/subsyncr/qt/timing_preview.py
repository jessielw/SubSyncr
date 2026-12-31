"""A read-only preview of subtitle timing changes."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from pysubs2.time import ms_to_str

from subsyncr.core.models import SyncJob
from subsyncr.core.timing_preview import (
    Cue,
    PreviewError,
    TimingPreview,
    compare_job_timings,
)
from subsyncr.qt.sizing import SPACING
from subsyncr.qt.widgets import enable_row_stripes, run_off_thread


def _range_text(cue: Cue) -> str:
    start = ms_to_str(cue.start_ms, fractions=True)
    end = ms_to_str(cue.end_ms, fractions=True)
    return f"{start} → {end}"


def _file_label(path: Path, parent: QWidget) -> QLabel:
    label = QLabel(parent)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setText(path.name)
    label.setToolTip(str(path))
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    label.setWordWrap(True)
    return label


class TimingPreviewDialog(QDialog):
    def __init__(
        self, preview: TimingPreview, parent: QWidget, *, from_backup: bool
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Subtitle timing preview")
        self.resize(940, 360)

        files = QFormLayout()
        files.addRow(
            "Original backup" if from_backup else "Original",
            _file_label(preview.original, self),
        )
        files.addRow("Synced", _file_label(preview.synced, self))

        self.table = QTableWidget(len(preview.samples), 5, self)
        self.table.setHorizontalHeaderLabels(
            (
                "Position",
                "Original timing",
                "Synced timing",
                "Start shift",
                "Subtitle text",
            )
        )
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().hide()
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        enable_row_stripes(self.table)

        positions = {
            1: ("Only match",),
            2: ("First match", "Last match"),
            3: ("First match", "Middle match", "Last match"),
        }
        for row, sample in enumerate(preview.samples):
            values = (
                positions[len(preview.samples)][row],
                _range_text(sample.before),
                _range_text(sample.after),
                f"{sample.shift_ms / 1000:+.3f} s" if sample.shift_ms else "0.000 s",
                sample.before.text,
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                if column == 3:
                    item.setTextAlignment(
                        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                    )
                self.table.setItem(row, column, item)
        self.table.resizeRowsToContents()

        summary = (
            f"Matched {preview.matched_count} of {preview.original_count} original "
            "cues in the current files. Use the synced times to spot-check playback."
        )
        if from_backup:
            summary += " The backup can predate the most recent sync."
        status = QLabel(summary, self)
        status.setWordWrap(True)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, parent=self)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.setSpacing(SPACING)
        layout.addLayout(files)
        layout.addWidget(self.table, 1)
        if preview.modified_since_sync:
            changed = " and ".join(preview.modified_since_sync)
            notice = QLabel(
                f"Files modified after this run: {changed}. "
                "The preview uses the current files on disk.",
                self,
            )
            notice.setWordWrap(True)
            layout.addWidget(notice)
        layout.addWidget(status)
        layout.addWidget(buttons)


def show_timing_preview(
    job: SyncJob, parent: QWidget, *, finished_at: float | None = None
) -> None:
    try:
        preview = run_off_thread(
            lambda: compare_job_timings(job, finished_at=finished_at)
        )
    except PreviewError as exc:
        message = QMessageBox(parent)
        message.setWindowTitle("Subtitle timing preview")
        message.setIcon(QMessageBox.Icon.Information)
        message.setTextFormat(Qt.TextFormat.PlainText)
        message.setText(str(exc))
        message.exec()
        message.deleteLater()
        return
    dialog = TimingPreviewDialog(
        preview, parent, from_backup=job.options.files.overwrite_input
    )
    dialog.exec()
    dialog.deleteLater()
