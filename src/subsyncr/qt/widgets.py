"""Widgets shared by more than one dialog.

Each of these existed two or three times over before it lived here: a line
edit with a browse button was written once per dialog, and the ffmpeg status
line was duplicated verbatim between the main window and the settings dialog.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path
import threading

from PySide6.QtCore import QEventLoop, QMimeData, QObject, QSize, Qt, Signal, Slot
from PySide6.QtGui import QKeySequence, QPalette, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from subsyncr.core import engines
from subsyncr.core.engines import EngineId
from subsyncr.core.ffmpeg import probe
from subsyncr.core.scanner import (
    MEDIA_EXTENSIONS,
    SPEECH_EXTENSIONS,
    SUBTITLE_EXTENSIONS,
    SUBTITLE_REFERENCE_EXTENSIONS,
)
from subsyncr.qt import recent
from subsyncr.qt.icons import Icon
from subsyncr.qt.palette import alternate_base, ok_color, warn_color
from subsyncr.qt.sizing import INLINE_ICON_SIZE, SUBTITLE_LIST_HEIGHT
from subsyncr.qt.theme import ThemeManager

ALL_FILES = "All files (*)"


class _Finished(QObject):
    done = Signal()


def run_off_thread[T](work: Callable[[], T]) -> T:
    """Run ``work`` on a thread and return its result, without freezing the UI.

    For slow, one-shot jobs a dialog has to wait for anyway - a folder scan
    on a network share, matching hundreds of files. The caller still gets a
    plain return value (or the exception), but while it waits the event loop
    keeps painting, so the window is never marked Not Responding. Mouse and
    keyboard input is held back until the work is done, so nothing can be
    clicked twice or closed out from under it.
    """
    outcome: dict[str, object] = {}
    finished = _Finished()
    loop = QEventLoop()
    # Queued: delivered on this thread once the loop below is running, even
    # if the work is over before it starts.
    finished.done.connect(loop.quit, Qt.ConnectionType.QueuedConnection)

    def target() -> None:
        try:
            outcome["value"] = work()
        except BaseException as exc:  # Re-raised on the calling thread.
            outcome["error"] = exc
        finally:
            finished.done.emit()

    QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
    try:
        threading.Thread(target=target, name="subsyncr-ui-work", daemon=True).start()
        loop.exec(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
    finally:
        QApplication.restoreOverrideCursor()
    if "error" in outcome:
        raise outcome["error"]  # type: ignore[misc]
    return outcome["value"]  # type: ignore[return-value]


def local_paths(mime: QMimeData) -> list[Path]:
    """The files and folders on this machine that a drag carries."""
    return [Path(url.toLocalFile()) for url in mime.urls() if url.isLocalFile()]


def _patterns(suffixes: Iterable[str]) -> str:
    return " ".join(f"*{suffix}" for suffix in sorted(suffixes))


def _filter(*groups: tuple[str, Iterable[str]]) -> str:
    """Build a QFileDialog filter from the extension sets the scanner uses.

    Derived rather than written out so the browse dialog and the folder scan
    can never disagree about what counts as a media file - they did, and a
    .wmv that dropping onto the window accepted could not be browsed to.
    """
    parts = [f"{label} ({_patterns(suffixes)})" for label, suffixes in groups]
    parts.append(ALL_FILES)
    return ";;".join(parts)


MEDIA_FILTER = _filter(
    ("Media files", MEDIA_EXTENSIONS),
    ("Subtitle reference", SUBTITLE_REFERENCE_EXTENSIONS),
    ("Serialized speech", SPEECH_EXTENSIONS),
)
SUBTITLE_FILTER = _filter(("Subtitle files", SUBTITLE_EXTENSIONS))


class PathField(QWidget):
    """A line edit with a browse button, for a file or a directory."""

    def __init__(
        self,
        *,
        file_filter: str | None = None,
        caption: str = "",
        on_change: Callable[[], None] | None = None,
        remember: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        # No filter means this field names a directory.
        self._filter = file_filter
        # Off for fields that point at tools rather than media, so browsing to
        # ffmpeg does not send the next video picker into its bin folder.
        self._remember = remember
        self._caption = caption or (
            "Select file" if file_filter is not None else "Select folder"
        )
        self.edit = QLineEdit(self)
        if on_change is not None:
            self.edit.textChanged.connect(lambda _: on_change())
        self.button = QToolButton(self)
        self.button.setToolTip("Browse...")
        self.button.clicked.connect(self._browse)
        manager = ThemeManager.for_app()
        if manager is not None:
            manager.register(self.button, Icon.BROWSE, INLINE_ICON_SIZE)
        else:  # pragma: no cover - only without a QApplication
            self.button.setText("...")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addWidget(self.edit, 1)
        layout.addWidget(self.button)

    def text(self) -> str:
        return self.edit.text().strip()

    def set_text(self, value: str) -> None:
        self.edit.setText(value)

    @Slot()
    def _browse(self) -> None:
        start = recent.start_for(self.text()) if self._remember else self.text()
        if self._filter is None:
            selected = QFileDialog.getExistingDirectory(self, self._caption, start)
        else:
            selected, _ = QFileDialog.getOpenFileName(
                self, self._caption, start, self._filter
            )
        if selected:
            self.set_text(selected)
            if self._remember:
                recent.remember(selected)


class SubtitleList(QWidget):
    """Any number of subtitle files, gathered over one or more browses."""

    def __init__(
        self,
        *,
        on_change: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_change = on_change
        self._paths: list[Path] = []
        self.list = QListWidget(self)
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.list.setFixedHeight(SUBTITLE_LIST_HEIGHT)
        self.list.itemSelectionChanged.connect(self._update_remove)
        self.add_button = QPushButton("Add...", self)
        self.add_button.setToolTip("Choose one or more subtitles")
        self.add_button.clicked.connect(self._browse)
        self.remove_button = QPushButton("Remove", self)
        self.remove_button.setToolTip("Take the selected subtitles off the list")
        self.remove_button.setEnabled(False)
        self.remove_button.clicked.connect(self.remove_selected)
        QShortcut(
            QKeySequence(QKeySequence.StandardKey.Delete),
            self.list,
            self.remove_selected,
            context=Qt.ShortcutContext.WidgetShortcut,
        )
        buttons = QVBoxLayout()
        buttons.setSpacing(4)
        buttons.addWidget(self.add_button)
        buttons.addWidget(self.remove_button)
        buttons.addStretch(1)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addWidget(self.list, 1)
        layout.addLayout(buttons)

    def paths(self) -> list[Path]:
        return list(self._paths)

    def add_paths(self, paths: Iterable[Path]) -> None:
        """Append files, skipping any already listed."""
        # dict.fromkeys also drops repeats within the additions themselves.
        added = [path for path in dict.fromkeys(paths) if path not in self._paths]
        if not added:
            return
        for path in added:
            self._paths.append(path)
            item = QListWidgetItem(path.name)
            item.setToolTip(str(path))
            self.list.addItem(item)
        self._changed()

    def set_outputs(self, outputs: Iterable[Path]) -> None:
        """Show in each row's tooltip where its synced file will go."""
        for index, (path, output) in enumerate(zip(self._paths, outputs, strict=True)):
            self.list.item(index).setToolTip(f"{path}\nOutput: {output}")

    @Slot()
    def remove_selected(self) -> None:
        rows = sorted(
            (index.row() for index in self.list.selectedIndexes()), reverse=True
        )
        if not rows:
            return
        for row in rows:
            # The path goes first: taking the item moves the selection.
            del self._paths[row]
            self.list.takeItem(row)
        self._changed()

    def _changed(self) -> None:
        if self._on_change is not None:
            self._on_change()

    @Slot()
    def _update_remove(self) -> None:
        self.remove_button.setEnabled(bool(self.list.selectedIndexes()))

    @Slot()
    def _browse(self) -> None:
        current = str(self._paths[-1].parent) if self._paths else ""
        selected, _ = QFileDialog.getOpenFileNames(
            self, "Select subtitles", recent.start_for(current), SUBTITLE_FILTER
        )
        if selected:
            recent.remember(selected[0])
            self.add_paths(Path(name) for name in selected)


class EngineCombo(QComboBox):
    """Every registered engine, for picking which one a batch runs with."""

    def __init__(self, engine: EngineId, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._default = engine
        for spec in engines.all_specs():
            self.addItem(spec.label, spec.id)
        self.set_engine(engine)

    def engine(self) -> EngineId:
        # Qt hands enum item data back as a plain str; parse it back.
        return EngineId.parse(self.currentData(), self._default)

    def set_engine(self, engine: EngineId) -> None:
        index = self.findData(engine)
        if index >= 0:
            self.setCurrentIndex(index)


class FFmpegStatusLabel(QLabel):
    """Whether ffmpeg can be found, in a colour that suits the theme."""

    def __init__(self, parent: QWidget | None = None, *, wrap: bool = True) -> None:
        super().__init__(parent)
        # A status bar has one line to give; a form row can take as many as
        # the message needs.
        self.setWordWrap(wrap)
        self._wrap = wrap
        self._ready = False
        manager = ThemeManager.for_app()
        if manager is not None:
            manager.changed.connect(self._recolor)

    def refresh(self, configured_path: str = "") -> bool:
        status = probe(configured_path)
        self._ready = status.ready
        self.setText(status.message)
        if not self._wrap:
            # Elided rather than truncated, so a long ffmpeg path still shows
            # the part that identifies it.
            self.setToolTip(status.message)
        self._recolor()
        return status.ready

    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        if self._wrap:
            return hint
        # Without this a long path forces the whole status bar wider.
        hint.setWidth(0)
        return hint

    @Slot()
    def _recolor(self) -> None:
        # From the application palette, not this widget's: during a theme
        # change the widget still holds the old one, because Qt propagates it
        # by posted event. A default QPalette has no resolve bits, so this
        # overrides the text colour and leaves the rest inherited.
        override = QPalette()
        override.setColor(
            self.foregroundRole(), ok_color() if self._ready else warn_color()
        )
        self.setPalette(override)


class _RowStripes(QObject):
    """Keeps a view's alternating row colour readable across theme changes.

    Parented to the view, so the connection to the theme manager dies with it
    rather than firing at a deleted C++ object.
    """

    def __init__(self, view: QAbstractItemView) -> None:
        super().__init__(view)
        self._view = view
        manager = ThemeManager.for_app()
        if manager is not None:
            manager.changed.connect(self.apply)
        self.apply()

    @Slot()
    def apply(self) -> None:
        # Computed from the application palette, which setColorScheme updates
        # synchronously; the widget's own palette is still the old one at this
        # point, because Qt propagates that to widgets by posted event.
        #
        # A default QPalette carries no resolve bits, so assigning one that
        # sets a single role overrides just that role and leaves everything
        # else inherited - and still following the scheme.
        override = QPalette()
        override.setColor(QPalette.ColorRole.AlternateBase, alternate_base())
        self._view.setPalette(override)


def enable_row_stripes(view: QAbstractItemView) -> None:
    """Turn on alternating rows, in a colour that suits the scheme."""
    view.setAlternatingRowColors(True)
    _RowStripes(view)
