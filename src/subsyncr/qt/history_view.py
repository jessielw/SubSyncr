"""Completed-job history, with search and requeue."""

from __future__ import annotations

from datetime import datetime

from PySide6.QtCore import Qt, Slot
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from subsyncr.core.models import JobStatus, SyncJob
from subsyncr.core.scanner import needs_ffmpeg
from subsyncr.core.store import HistoryEntry, JobStore
from subsyncr.qt.icons import Icon
from subsyncr.qt.palette import status_color
from subsyncr.qt.sizing import SIZE_HISTORY, SPACING
from subsyncr.qt.theme import ThemeManager
from subsyncr.qt.timing_preview import show_timing_preview
from subsyncr.qt.widgets import enable_row_stripes

_LABELS = {
    JobStatus.SUCCEEDED: "Done",
    JobStatus.FAILED: "Failed",
    JobStatus.CANCELLED: "Cancelled",
    JobStatus.SKIPPED_LOW_QUALITY: "Low quality",
}


class HistoryDialog(QDialog):
    def __init__(
        self, store: JobStore, history_limit: int, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("History")
        self.resize(*SIZE_HISTORY)
        self._theme = ThemeManager.for_app()
        self._store = store
        self._limit = max(1, history_limit or 500)
        self._entries: list[HistoryEntry] = []
        self._requeue: list[SyncJob] = []
        self.action = "requeue"

        self.search = QLineEdit(self)
        self.search.setPlaceholderText("Filter by file name...")
        self.search.textChanged.connect(self._reload)
        clear = QPushButton("Clear history", self)
        clear.clicked.connect(self._clear)
        search_row = QHBoxLayout()
        search_row.setSpacing(SPACING)
        search_row.addWidget(self.search, 1)
        search_row.addWidget(clear)

        self.table = QTableWidget(0, 6, self)
        self.table.setHorizontalHeaderLabels(
            ("Finished", "Status", "Subtitle", "Offset", "Score", "Detail")
        )
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        enable_row_stripes(self.table)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        for column in (0, 1, 3, 4):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        for column in (2, 5):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)

        self.summary = QLabel(self)
        requeue = QPushButton("Requeue selected", self)
        requeue.clicked.connect(self._accept_requeue)
        self._rerun = QPushButton("Rerun with another track…", self)
        self._rerun.clicked.connect(lambda: self._accept_completed("rerun"))
        self._use_subtitle = QPushButton("Use synced subtitle as reference…", self)
        self._use_subtitle.clicked.connect(
            lambda: self._accept_completed("use_subtitle")
        )
        self._preview = QPushButton("Preview timing…", self)
        self._preview.clicked.connect(self._preview_timing)
        self.table.itemSelectionChanged.connect(self._update_actions)
        if self._theme is not None:
            self._theme.register(clear, Icon.REMOVE)
            self._theme.register(requeue, Icon.RETRY)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, parent=self)
        buttons.rejected.connect(self.reject)
        buttons.addButton(requeue, QDialogButtonBox.ButtonRole.ActionRole)
        buttons.addButton(self._preview, QDialogButtonBox.ButtonRole.ActionRole)
        buttons.addButton(self._rerun, QDialogButtonBox.ButtonRole.ActionRole)
        buttons.addButton(self._use_subtitle, QDialogButtonBox.ButtonRole.ActionRole)

        layout = QVBoxLayout(self)
        layout.setSpacing(SPACING)
        layout.addLayout(search_row)
        layout.addWidget(self.table, 1)
        layout.addWidget(self.summary)
        layout.addWidget(buttons)
        self._reload()

    @Slot()
    def _reload(self) -> None:
        self._entries = self._store.history(
            limit=self._limit, search=self.search.text()
        )
        self.table.setRowCount(len(self._entries))
        for row, entry in enumerate(self._entries):
            finished = datetime.fromtimestamp(entry.finished_at).strftime(
                "%Y-%m-%d %H:%M"
            )
            offset = (
                f"{entry.offset_seconds:+.3f}s"
                if entry.offset_seconds is not None
                else "-"
            )
            score = f"{entry.score:.1f}" if entry.score is not None else "-"
            detail = entry.error
            if not detail and entry.duration_seconds:
                detail = f"{entry.duration_seconds:.1f}s"
                if entry.used_speech_cache:
                    detail += ", reused cached speech"
            values = (
                finished,
                _LABELS.get(entry.status, entry.status.value),
                entry.subtitle_path.name,
                offset,
                score,
                detail,
            )
            for column, text in enumerate(values):
                item = QTableWidgetItem(text)
                if column == 1:
                    color = status_color(entry.status, self.palette())
                    if color is not None:
                        item.setForeground(color)
                if column == 2:
                    item.setToolTip(
                        f"{entry.subtitle_path}\nreference: {entry.reference_path}"
                    )
                if column in (3, 4):
                    item.setTextAlignment(
                        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                    )
                self.table.setItem(row, column, item)
        self.summary.setText(f"{len(self._entries)} entries")
        self._update_actions()

    @Slot()
    def _clear(self) -> None:
        confirmed = QMessageBox.question(
            self,
            "Clear history",
            "Delete every history entry? This cannot be undone.",
        )
        if confirmed is QMessageBox.StandardButton.Yes:
            self._store.clear_history()
            self._reload()

    @Slot()
    def _accept_requeue(self) -> None:
        selected = self._selected_entries()
        if not selected:
            QMessageBox.information(self, "Requeue", "Select one or more rows first.")
            return
        self._requeue = [entry.to_job() for entry in selected]
        self.accept()

    def _selected_entries(self) -> list[HistoryEntry]:
        return [
            self._entries[index.row()]
            for index in self.table.selectionModel().selectedRows()
            if index.row() < len(self._entries)
        ]

    @Slot()
    def _update_actions(self) -> None:
        selected = self._selected_entries()
        successful = bool(selected) and all(
            entry.status is JobStatus.SUCCEEDED for entry in selected
        )
        self._rerun.setEnabled(
            successful and all(needs_ffmpeg(entry.reference_path) for entry in selected)
        )
        self._use_subtitle.setEnabled(successful and len(selected) == 1)
        self._preview.setEnabled(successful and len(selected) == 1)

    @Slot()
    def _preview_timing(self) -> None:
        selected = self._selected_entries()
        if len(selected) == 1 and selected[0].status is JobStatus.SUCCEEDED:
            entry = selected[0]
            show_timing_preview(entry.to_job(), self, finished_at=entry.finished_at)

    def _accept_completed(self, action: str) -> None:
        self.action = action
        self._requeue = [entry.to_job() for entry in self._selected_entries()]
        self.accept()

    def jobs(self) -> list[SyncJob]:
        return self._requeue
