"""Main window: queue table, live log, and the toolbar that drives them."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import contextlib
from pathlib import Path
import threading
import time

from PySide6.QtCore import (
    QByteArray,
    QPoint,
    QSettings,
    QSize,
    Qt,
    QTimer,
    QUrl,
    Signal,
    Slot,
)
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QCloseEvent,
    QDesktopServices,
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QKeySequence,
)
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from subsyncr import __version__
from subsyncr.core import engines, logger, reference
from subsyncr.core.config import (
    AppConfig,
    cache_dir,
    config_path,
    data_dir,
    database_path,
    speech_cache_dir,
)
from subsyncr.core.embedded import IMAGE_CODECS, PGS_CODEC, Track
from subsyncr.core.engine import can_choose_reference, first_capable
from subsyncr.core.engines import EngineId
from subsyncr.core.matcher import extract_identifier, identifier_conflict
from subsyncr.core.models import JobStatus, ReferenceTrack, SyncJob
from subsyncr.core.planner import rerun_jobs
from subsyncr.core.queue import QueueCounts, SyncQueue
from subsyncr.core.scanner import (
    MEDIA_EXTENSIONS,
    SUBTITLE_EXTENSIONS,
    needs_ffmpeg,
    scan_folder,
)
from subsyncr.core.speech_cache import SpeechCache
from subsyncr.core.store import JobStore
from subsyncr.qt import recent
from subsyncr.qt.add_job import AddJobDialog
from subsyncr.qt.bridge import QueueBridge
from subsyncr.qt.history_view import HistoryDialog
from subsyncr.qt.icons import Icon
from subsyncr.qt.match_view import BatchMatchDialog
from subsyncr.qt.queue_view import COLUMN_PROGRESS, JobTableModel, JobTableView
from subsyncr.qt.reference_view import ReferenceDialog
from subsyncr.qt.settings_view import SettingsDialog
from subsyncr.qt.sizing import (
    ICON_SIZE,
    SIZE_MAIN_MINIMUM,
    SIZE_MAIN_WINDOW,
    SPACING,
)
from subsyncr.qt.splitter import GripSplitter
from subsyncr.qt.theme import ThemeManager, apply_theme
from subsyncr.qt.timing_preview import show_timing_preview
from subsyncr.qt.widgets import FFmpegStatusLabel, local_paths, run_off_thread

_MAX_LOG_BLOCKS = 5000

# Don't guess at a rate until a couple of jobs have actually finished.
_MIN_SAMPLES_FOR_ETA = 2


class MainWindow(QMainWindow):
    # Emitted from a probe thread with (request, {video: tracks or None}).
    _tracks_read = Signal(int, object)

    def __init__(
        self,
        *,
        config: AppConfig | None = None,
        store: JobStore | None = None,
        settings: QSettings | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.settings = settings or QSettings()
        recent.attach(self.settings)
        self.config = config or AppConfig.load()
        self.store = store or JobStore(database_path())
        self.cache = SpeechCache(
            speech_cache_dir(), enabled=self.config.speech_cache_enabled
        )
        self.queue = SyncQueue(self.store, self.config, self.cache)
        self.bridge = QueueBridge(self.queue, self)

        self.setWindowTitle("SubSyncr")
        self.setAcceptDrops(True)
        self.setMinimumSize(*SIZE_MAIN_MINIMUM)
        self.resize(*SIZE_MAIN_WINDOW)
        self.theme = ThemeManager.for_app()

        self.model = JobTableModel(self.queue, self)
        self.table = JobTableView(self.model, self)
        self.table.selectionModel().selectionChanged.connect(self._update_actions)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_table_menu)

        self.log = QPlainTextEdit(self)
        self.log.setReadOnly(True)
        self.log.setPlaceholderText("Engine output appears here while jobs run.")
        self.log.document().setMaximumBlockCount(_MAX_LOG_BLOCKS)

        self.splitter = GripSplitter(Qt.Orientation.Vertical, self)
        self.splitter.setObjectName("mainSplitter")
        queue_panel = QWidget(self.splitter)
        queue_layout = QVBoxLayout(queue_panel)
        queue_layout.setContentsMargins(0, 0, 0, 0)
        queue_layout.setSpacing(0)
        queue_layout.addWidget(self.table, 1)
        self.result_actions = QWidget(queue_panel)
        queue_layout.addWidget(self.result_actions)
        self.splitter.addWidget(queue_panel)
        self.splitter.addWidget(self.log)
        self.splitter.setStretchFactor(0, 4)
        self.splitter.setStretchFactor(1, 1)
        self.setCentralWidget(self.splitter)

        self.queue_label = QLabel(self)
        # One line: the status bar has no room to wrap a long ffmpeg path.
        self.ffmpeg_label = FFmpegStatusLabel(self, wrap=False)
        self.statusBar().addWidget(self.queue_label, 1)
        self.statusBar().addPermanentWidget(self.ffmpeg_label)
        self.statusBar().setSizeGripEnabled(True)

        # Batch timing, for the estimate in the status bar.
        self._batch_started: float | None = None
        self._batch_baseline = 0

        # The Sync against menu waiting on a background track read, if any:
        # (request number, menu, jobs, tracks already known).
        self._track_request = 0
        self._track_menu: (
            tuple[int, QMenu, list[SyncJob], dict[Path, list[Track] | None]] | None
        ) = None

        self._build_toolbar()
        self._build_result_actions()
        self._build_menus()
        self._connect_bridge()
        self._restore_window_state()
        self._update_status()
        self._update_ffmpeg_status()
        self._update_actions()

    # -- construction ----------------------------------------------------

    def _build_result_actions(self) -> None:
        layout = QHBoxLayout(self.result_actions)
        layout.setContentsMargins(SPACING, 0, SPACING, 0)
        for action in (self.preview_timing_action, self.open_folder_action):
            button = QToolButton(self.result_actions)
            button.setDefaultAction(action)
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            layout.addWidget(button)
        layout.addStretch(1)

    def _action(
        self,
        label: str,
        icon: Icon,
        callback: Callable[[], object],
        *,
        tip: str,
        shortcut: QKeySequence.StandardKey | str | None = None,
    ) -> QAction:
        action = QAction(label, self)
        action.triggered.connect(callback)
        action.setToolTip(tip)
        # Shown in the status bar on hover, so the toolbar itself stays terse.
        action.setStatusTip(tip)
        if shortcut is not None:
            action.setShortcut(shortcut)
        if self.theme is not None:
            self.theme.register(action, icon)
        return action

    def _build_toolbar(self) -> None:
        toolbar = QToolBar("Queue", self)
        toolbar.setObjectName("queueToolbar")
        toolbar.setIconSize(QSize(ICON_SIZE, ICON_SIZE))
        toolbar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        toolbar.setMovable(False)
        self.addToolBar(toolbar)

        self.match_action = self._action(
            "Match folders",
            Icon.MATCH,
            self._match_folders,
            tip="Scan a video folder and a subtitle folder, and review the pairings",
            shortcut=QKeySequence.StandardKey.Open,
        )
        self.add_action = self._action(
            "Add job",
            Icon.ADD,
            self._add_job,
            tip="Queue a single reference and subtitle pair",
            shortcut=QKeySequence.StandardKey.New,
        )
        self.remove_action = self._action(
            "Remove",
            Icon.REMOVE,
            self._remove_selected,
            tip="Remove the selected jobs from the queue",
            shortcut=QKeySequence.StandardKey.Delete,
        )
        self.retry_action = self._action(
            "Retry",
            Icon.RETRY,
            self._retry_selected,
            tip="Queue the selected failed, cancelled or low-quality jobs again",
            shortcut="Ctrl+R",
        )
        self.clear_action = self._action(
            "Clear finished",
            Icon.CLEAR,
            self._clear_finished,
            tip="Remove every job that has finished, however it ended",
        )
        self.start_action = self._action(
            "Start queue",
            Icon.START,
            self._start_queue,
            tip="Start working through the queued jobs",
            shortcut="Ctrl+Return",
        )
        self.stop_action = self._action(
            "Stop after current",
            Icon.STOP,
            self.queue.stop,
            tip="Let the running jobs finish, then stop",
            shortcut="Ctrl+.",
        )
        self.cancel_action = self._action(
            "Cancel running",
            Icon.CANCEL,
            self._cancel_selected,
            tip="Cancel the selected running jobs, or all of them if none is selected",
        )
        self.history_action = self._action(
            "History",
            Icon.HISTORY,
            self._show_history,
            tip="Search finished jobs and queue them again",
            shortcut="Ctrl+H",
        )
        self.settings_action = self._action(
            "Settings",
            Icon.SETTINGS,
            self._show_settings,
            tip="Engines, concurrency, matching and file handling",
            shortcut=QKeySequence.StandardKey.Preferences,
        )
        self.about_action = self._action(
            "About SubSyncr",
            Icon.ABOUT,
            self._show_about,
            tip="Version, engines and where things are stored",
        )
        self.docs_action = self._action(
            "Documentation",
            Icon.ABOUT,
            lambda: QDesktopServices.openUrl(
                QUrl("https://github.com/jessielw/SubSyncr#readme")
            ),
            tip="Read setup instructions and the first-sync guide",
        )
        self.report_action = self._action(
            "Report a problem",
            Icon.OPEN_FOLDER,
            lambda: QDesktopServices.openUrl(
                QUrl("https://github.com/jessielw/SubSyncr/issues/new/choose")
            ),
            tip="Open the issue form; no diagnostics are sent automatically",
        )
        self.diagnostics_action = self._action(
            "Copy diagnostics",
            Icon.ABOUT,
            self._copy_diagnostics,
            tip="Copy versions and platform details without media paths or history",
        )
        self.quit_action = self._action(
            "Quit",
            Icon.QUIT,
            self.close,
            tip="Close SubSyncr",
            shortcut=QKeySequence.StandardKey.Quit,
        )
        self.open_folder_action = self._action(
            "Open output folder",
            Icon.OPEN_FOLDER,
            self._open_containing_folder,
            tip="Show the selected job's output folder in the file manager",
        )
        self.open_subtitle_action = self._action(
            "Open synced subtitle",
            Icon.OPEN_FOLDER,
            self._open_synced_subtitle,
            tip="Open the selected job's synced subtitle in your default app",
        )
        self.preview_timing_action = self._action(
            "Preview timing…",
            Icon.CHOOSE,
            self._preview_timing,
            tip="Compare original and synced cue times for the selected job",
        )

        for group in (
            (self.match_action, self.add_action),
            (self.start_action, self.stop_action, self.cancel_action),
            (self.settings_action, self.history_action),
        ):
            if toolbar.actions():
                toolbar.addSeparator()
            for action in group:
                toolbar.addAction(action)

    def _build_menus(self) -> None:
        """The same action objects again, so enabled state stays in one place."""
        menus: tuple[tuple[str, tuple[QAction | None, ...]], ...] = (
            ("&File", (self.match_action, self.add_action, None, self.quit_action)),
            (
                "&Queue",
                (
                    self.start_action,
                    self.stop_action,
                    self.cancel_action,
                    None,
                    self.retry_action,
                    self.remove_action,
                    self.clear_action,
                    None,
                    self.preview_timing_action,
                    self.open_subtitle_action,
                    self.open_folder_action,
                ),
            ),
            ("&Tools", (self.history_action, self.settings_action)),
            (
                "&Help",
                (
                    self.docs_action,
                    self.report_action,
                    self.diagnostics_action,
                    None,
                    self.about_action,
                ),
            ),
        )
        bar = self.menuBar()
        for title, actions in menus:
            menu = bar.addMenu(title)
            for action in actions:
                if action is None:
                    menu.addSeparator()
                else:
                    menu.addAction(action)

    @Slot(QPoint)
    def _show_table_menu(self, position: QPoint) -> None:
        menu = QMenu(self.table)
        for action in (
            self.start_action,
            self.cancel_action,
            None,
            self.retry_action,
            self.remove_action,
            None,
            self.preview_timing_action,
            self.open_subtitle_action,
            self.open_folder_action,
        ):
            if action is None:
                menu.addSeparator()
            else:
                menu.addAction(action)
        menu.addSeparator()
        menu.addMenu(self._reference_menu(menu))
        selected = self.model.jobs_for_rows(self.table.selected_rows())
        if selected and all(job.status is JobStatus.SUCCEEDED for job in selected):
            rerun = menu.addAction("Rerun with another track…")
            rerun.setEnabled(all(needs_ffmpeg(job.reference_path) for job in selected))
            rerun.triggered.connect(lambda: self._rerun_with_reference(selected))
            use_subtitle = menu.addAction("Use synced subtitle as reference…")
            use_subtitle.setEnabled(len(selected) == 1)
            use_subtitle.triggered.connect(
                lambda: self._use_synced_subtitle(selected[0])
            )
        menu.exec(self.table.viewport().mapToGlobal(position))
        # A track read still running has nowhere to show its answer now.
        self._track_menu = None
        menu.deleteLater()

    def _reference_menu(self, parent: QMenu) -> QMenu:
        """Pick what the selected jobs align against.

        Lists the video's own tracks when every selected job shares one video;
        across several videos only the choices that mean the same thing for
        each of them are offered.
        """
        menu = QMenu("Sync against", parent)
        jobs = [
            job
            for job in self.model.jobs_for_rows(self.table.selected_rows())
            if job.status not in (JobStatus.RUNNING, JobStatus.SUCCEEDED)
            and needs_ffmpeg(job.reference_path)
            and first_capable(job) is not None
        ]
        if not jobs:
            menu.setEnabled(False)
            return menu
        self._fill_reference_menu(menu, jobs, {})
        return menu

    def _fill_reference_menu(
        self,
        menu: QMenu,
        jobs: list[SyncJob],
        probed: dict[Path, list[Track] | None],
    ) -> None:
        """(Re)build the menu from the tracks known so far.

        Only tracks already read are used here. Reading one means ffprobe, a
        second or more per video on a share, and this runs on the GUI thread:
        any video not read yet is read in the background, and the menu fills
        itself in when the answer arrives. ``probed`` holds those answers.
        """
        menu.clear()

        def current(job: SyncJob) -> str | None:
            track = job.reference_track
            return track.token if track is not None and track.chosen else None

        picked = {current(job) for job in jobs}
        ids = [job.id for job in jobs]
        group = QActionGroup(menu)

        def add(
            label: str,
            apply: Callable[[], object],
            checked: bool,
            enabled: bool = True,
        ) -> None:
            action = QAction(label, menu)
            action.setCheckable(True)
            action.setEnabled(enabled)
            action.setChecked(checked)
            action.triggered.connect(lambda _=False: apply())
            group.addAction(action)
            menu.addAction(action)

        def offer(
            label: str, choice: ReferenceTrack | None, enabled: bool = True
        ) -> None:
            token = choice.token if choice is not None else None
            add(
                label,
                lambda: self.queue.set_reference(ids, choice),
                picked == {token},
                enabled,
            )

        def note(text: str) -> None:
            menu.addAction(text).setEnabled(False)

        offer("Automatic", None)
        audio = ReferenceTrack.audio(chosen=True)
        offer("Audio", audio, all(can_choose_reference(job, audio) for job in jobs))
        menu.addAction(
            "Review reference tracks…", lambda: self._review_queue_references(jobs)
        )
        videos = list(dict.fromkeys(job.reference_path for job in jobs))
        ffmpeg_path = jobs[0].options.environment.ffmpeg_path
        found = {
            video: probed[video] if video in probed else self.queue.cached_tracks(video)
            for video in videos
        }
        unread = [
            video for video in videos if video not in probed and found[video] is None
        ]
        if unread:
            menu.addSeparator()
            note("Reading tracks...")
            self._read_tracks_later(menu, jobs, unread, ffmpeg_path, found)
            return
        if len(videos) > 1:
            self._language_choices(menu, jobs, found, add, note)
            return
        tracks = found[videos[0]]
        if not tracks:
            if tracks is None:
                note("Could not read this video's tracks")
            else:
                note("No subtitle tracks found")
            return
        menu.addSeparator()
        for track in tracks:
            if track.codec in IMAGE_CODECS and track.codec != PGS_CODEC:
                continue  # VobSub and friends: nothing any engine can read.
            choice = reference.from_track(track, chosen=True)
            details = [choice.describe()]
            if track.forced:
                details.append("forced")
            if track.default:
                details.append("default")
            offer(
                f"s:{track.index}  {', '.join(details)}",
                choice,
                all(can_choose_reference(job, choice) for job in jobs),
            )

    def _read_tracks_later(
        self,
        menu: QMenu,
        jobs: list[SyncJob],
        videos: list[Path],
        ffmpeg_path: str,
        known: dict[Path, list[Track] | None],
    ) -> None:
        """Probe these videos on a thread, then refill ``menu`` if still open."""
        self._track_request += 1
        request = self._track_request
        self._track_menu = (request, menu, jobs, known)

        def run() -> None:
            results: dict[Path, list[Track] | None] = {}
            for video in videos:
                try:
                    results[video] = self.queue.tracks_for(video, ffmpeg_path)
                except Exception:
                    results[video] = None
            # Queued across threads: the slot runs on the GUI thread.
            self._tracks_read.emit(request, results)

        threading.Thread(target=run, name="subsyncr-menu-probe", daemon=True).start()

    @Slot(int, object)
    def _on_tracks_read(
        self, request: int, results: dict[Path, list[Track] | None]
    ) -> None:
        pending = self._track_menu
        if pending is None or pending[0] != request:
            return  # The menu closed, or a newer one asked since.
        _, menu, jobs, known = pending
        self._track_menu = None
        self._fill_reference_menu(menu, jobs, {**known, **results})

    def _language_choices(
        self,
        menu: QMenu,
        jobs: list[SyncJob],
        found: dict[Path, list[Track] | None],
        add: Callable[[str, Callable[[], object], bool, bool], None],
        note: Callable[[str], None],
    ) -> None:
        """Across several videos, offer a track by language, not by stream.

        Each video gets its own best full track in that language, since an
        episode's stream numbers need not match the next one's.
        """
        if any(tracks is None for tracks in found.values()):
            note("Could not read every video's tracks")
            return
        readable = {video: tracks or [] for video, tracks in found.items()}
        choices = reference.shared_languages(list(readable.values()))
        if not choices:
            note("No track language all these videos share")
            return
        menu.addSeparator()
        for choice in choices:
            picks = {
                video: choice.in_video(tracks) for video, tracks in readable.items()
            }

            def apply(picks: dict[Path, ReferenceTrack | None] = picks) -> None:
                self.queue.set_references(
                    {job.id: picks[job.reference_path] for job in jobs}
                )

            checked = all(
                job.reference_track is not None
                and job.reference_track.chosen
                and job.reference_track == picks.get(job.reference_path)
                for job in jobs
            )
            enabled = all(
                (pick := picks[job.reference_path]) is not None
                and can_choose_reference(job, pick)
                for job in jobs
            )
            add(f"{choice.label}  (each video's own track)", apply, checked, enabled)

    @Slot()
    def _open_containing_folder(self) -> None:
        jobs = self.model.jobs_for_rows(self.table.selected_rows())
        if not jobs:
            return
        # The output is what there is to look at once a job is done, and it
        # sits beside the input before then.
        QDesktopServices.openUrl(
            QUrl.fromLocalFile(str(jobs[0].effective_output.parent))
        )

    @Slot()
    def _open_synced_subtitle(self) -> None:
        jobs = self.model.jobs_for_rows(self.table.selected_rows())
        if len(jobs) != 1 or jobs[0].status is not JobStatus.SUCCEEDED:
            return
        output = jobs[0].effective_output
        if not run_off_thread(output.is_file):
            self.statusBar().showMessage(f"Synced subtitle is missing: {output}", 6000)
        elif not QDesktopServices.openUrl(QUrl.fromLocalFile(str(output))):
            self.statusBar().showMessage("Could not open the synced subtitle", 6000)

    @Slot()
    def _preview_timing(self) -> None:
        jobs = self.model.jobs_for_rows(self.table.selected_rows())
        if len(jobs) == 1 and jobs[0].status is JobStatus.SUCCEEDED:
            show_timing_preview(jobs[0], self)

    @Slot()
    def _copy_diagnostics(self) -> None:
        from subsyncr.core.diagnostics import support_summary

        QApplication.clipboard().setText(support_summary())
        self.statusBar().showMessage(
            "Diagnostics copied (no media paths or history)", 5000
        )

    @Slot()
    def _show_about(self) -> None:
        names = ", ".join(spec.label for spec in engines.all_specs())
        QMessageBox.about(
            self,
            "About SubSyncr",
            f"<h3>SubSyncr {__version__}</h3>"
            "<p>A review-first batch queue for subtitle synchronization.</p>"
            f"<p><b>Engines</b><br>{names}</p>"
            "<p><b>Where things are stored</b><br>"
            f"Settings: {config_path()}<br>"
            f"Queue and history: {database_path()}<br>"
            f"Data: {data_dir()}<br>"
            f"Cache: {cache_dir()}</p>",
        )

    def _connect_bridge(self) -> None:
        # The bridge delivers in batches; each slot handles a whole batch, and
        # the status bar and actions are refreshed once per delivery.
        self.bridge.queue_changed.connect(self._queue_changed)
        self.bridge.jobs_changed.connect(self._jobs_changed)
        self.bridge.progress.connect(self._jobs_progress)
        self.bridge.logs.connect(self._append_logs)
        self.bridge.logs_dropped.connect(self._logs_dropped)
        self.bridge.running_changed.connect(self._running_changed)
        self.bridge.flushed.connect(self._queue_settled)
        self._tracks_read.connect(self._on_tracks_read)

    # -- bridge slots ----------------------------------------------------

    @Slot()
    def _queue_changed(self) -> None:
        self.model.refresh()

    @Slot(list)
    def _jobs_changed(self, job_ids: list[str]) -> None:
        self.model.touch_many(job_ids)

    @Slot(list)
    def _jobs_progress(self, job_ids: list[str]) -> None:
        self.model.touch_many(job_ids, COLUMN_PROGRESS, COLUMN_PROGRESS)

    @Slot(list)
    def _append_logs(self, entries: list[tuple[str, str, str]]) -> None:
        lines: list[str] = []
        for job_id, level, message in entries:
            # The model's copy, not queue.find: no lock, no scan per line.
            job = self.model.job_for_id(job_id)
            name = job.subtitle_path.name if job else job_id.split("-", 1)[0]
            lines.append(f"[{name}] {level}: {message}")
        # One insertion for the batch; each line still becomes its own block.
        self.log.appendPlainText("\n".join(lines))

    @Slot(int)
    def _logs_dropped(self, count: int) -> None:
        self.log.appendPlainText(
            f"[...] {count} lines not shown here; the log file has every line."
        )

    @Slot(bool)
    def _running_changed(self, running: bool) -> None:
        if running and self._batch_started is None:
            self._batch_started = time.monotonic()
            self._batch_baseline = self.queue.counts().finished
        elif not running:
            self._batch_started = None

    @Slot()
    def _queue_settled(self) -> None:
        self._update_status()
        self._update_actions()

    # -- drag and drop ---------------------------------------------------

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        paths = local_paths(event.mimeData())
        if not paths:
            return
        event.acceptProposedAction()
        # The next browse dialog opens where these came from.
        recent.remember(paths[0])
        # On Windows the drop arrives inside the OS drag-and-drop loop
        # (OLE's DoDragDrop), which blocks Explorer's UI thread until this
        # handler returns. Opening a modal dialog here nests a second event
        # loop inside that call and leaves Explorer stuck until the dialog
        # closes, so defer the actual handling to the next event loop tick,
        # once control has returned to the drag source.
        QTimer.singleShot(0, lambda: self._handle_dropped_paths(paths))

    def _handle_dropped_paths(self, paths: list[Path]) -> None:
        folders = [path for path in paths if path.is_dir()]
        files = [path for path in paths if path.is_file()]
        if len(folders) == 1 and not files:
            self._match_folders(video_folder=str(folders[0]))
        elif folders:
            self._match_dropped_mix(folders, files)
        elif files:
            self._match_dropped_files(files)

    def _match_dropped_mix(self, folders: list[Path], files: list[Path]) -> None:
        """Treat several folders, or folders and files, as one set of files."""
        recursive = self.config.recursive_scan
        suffix = self.config.output_suffix

        def work() -> list[list[Path]]:
            return [
                scan_folder(
                    folder,
                    MEDIA_EXTENSIONS | SUBTITLE_EXTENSIONS,
                    recursive=recursive,
                    output_suffix=suffix,
                )
                for folder in folders
            ]

        contents = run_off_thread(work)
        holds_media = [
            any(path.suffix.casefold() in MEDIA_EXTENSIONS for path in found)
            for found in contents
        ]
        if not files and len(folders) == 2 and sum(holds_media) == 1:
            # A plain video folder and subtitle folder, in whichever order the
            # file manager listed them, can stay a folder scan.
            video, subtitle = folders if holds_media[0] else reversed(folders)
            self._match_folders(video_folder=str(video), subtitle_folder=str(subtitle))
            return
        # Overlapping folders, or a file from one of them, must not count twice.
        gathered = dict.fromkeys(files)
        for found in contents:
            gathered.update(dict.fromkeys(found))
        self._match_dropped_files(list(gathered), chosen=False)

    def _match_dropped_files(self, files: list[Path], *, chosen: bool = True) -> None:
        """Review an explicit set of dropped files rather than a folder scan.

        ``chosen`` is False when folders supplied some of them, so nobody has
        vouched for every file belonging with the others.
        """
        media = [path for path in files if path.suffix.casefold() in MEDIA_EXTENSIONS]
        subtitles = [
            path for path in files if path.suffix.casefold() in SUBTITLE_EXTENSIONS
        ]
        if not media and not subtitles:
            QMessageBox.information(
                self, "Drop files", "Drop video or subtitle files to sync them."
            )
            return
        # One video dropped with a season's subtitles needs the matcher to find
        # the episode.
        mixed = (
            not chosen
            and bool(media)
            and any(
                identifier_conflict(
                    extract_identifier(media[0].stem), extract_identifier(path.stem)
                )
                for path in subtitles
            )
        )
        if len(media) <= 1 and not mixed:
            # At most one possible reference, so there is nothing to match by
            # name: whatever was dropped belongs together.
            self._run_add_job_dialog(
                self._build_add_job_dialog(
                    reference=media[0] if media else None, subtitles=subtitles
                )
            )
            return
        dialog = self._build_match_dialog(
            video_folder=str(media[0].parent),
            subtitle_folder=(
                str(subtitles[0].parent) if subtitles else str(media[0].parent)
            ),
        )
        dialog.load_files(media, subtitles)
        self._run_match_dialog(dialog)

    # -- toolbar slots ---------------------------------------------------

    def _build_match_dialog(
        self, *, video_folder: str = "", subtitle_folder: str = ""
    ) -> BatchMatchDialog:
        return BatchMatchDialog(
            self.config.sync,
            threshold=self.config.match_threshold,
            recursive=self.config.recursive_scan,
            fast_mode=self.config.fast_mode,
            output_suffix=self.config.output_suffix,
            video_folder=video_folder
            or str(self.settings.value("match/videoFolder", "")),
            subtitle_folder=subtitle_folder
            or str(self.settings.value("match/subtitleFolder", "")),
            read_tracks=self.queue.tracks_for,
            parent=self,
        )

    def _run_match_dialog(self, dialog: BatchMatchDialog) -> None:
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        # Remember the folders either way, so a cancelled scan is not retyped.
        self.settings.setValue("match/videoFolder", dialog.video_folder.text())
        self.settings.setValue("match/subtitleFolder", dialog.subtitle_folder.text())
        self._remember_batch_choices(
            dialog.fast_mode.isChecked(), dialog.engine.engine()
        )
        if accepted:
            self._queue_jobs(dialog.jobs(), "Queued")

    @Slot()
    def _match_folders(
        self, *, video_folder: str = "", subtitle_folder: str = ""
    ) -> None:
        dialog = self._build_match_dialog(
            video_folder=video_folder, subtitle_folder=subtitle_folder
        )
        if video_folder:
            dialog.scan()
        self._run_match_dialog(dialog)

    def _build_add_job_dialog(
        self, *, reference: Path | None = None, subtitles: Sequence[Path] = ()
    ) -> AddJobDialog:
        dialog = AddJobDialog(
            self.config.sync,
            output_suffix=self.config.output_suffix,
            fast_mode=self.config.fast_mode,
            parent=self,
        )
        if reference is not None:
            dialog.reference.set_text(str(reference))
        dialog.subtitles.add_paths(subtitles)
        # Put the cursor on whichever field still needs filling in.
        if reference is not None and not subtitles:
            dialog.subtitles.add_button.setFocus()
        elif subtitles and reference is None:
            dialog.reference.edit.setFocus()
        return dialog

    def _run_add_job_dialog(self, dialog: AddJobDialog) -> None:
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._remember_batch_choices(
                dialog.fast_mode.isChecked(), dialog.engine.engine()
            )
            self._queue_jobs(dialog.jobs(), "Queued")

    @Slot()
    def _add_job(self) -> None:
        self._run_add_job_dialog(self._build_add_job_dialog())

    def _remember_batch_choices(self, fast_mode: bool, engine: EngineId) -> None:
        """Carry per-batch choices into the next batch."""
        if fast_mode == self.config.fast_mode and engine is self.config.sync.engine:
            return
        self.config.fast_mode = fast_mode
        # The dialog's pick becomes the default, so Settings shows it too.
        self.config.sync.engine = engine
        with contextlib.suppress(OSError):
            self.config.save()

    def _queue_jobs(self, jobs: list[SyncJob], verb: str) -> None:
        added = self.queue.add(jobs, wait_for_start=True)
        if not added:
            return
        references = {job.reference_path for job in jobs}
        job_label = "job" if added == 1 else "jobs"
        reference_label = "reference" if len(references) == 1 else "references"
        detail = (
            f"{verb} {added} {job_label} across {len(references)} {reference_label}"
        )
        detail += " · Click Start queue when ready"
        self.statusBar().showMessage(detail, 6000)

    @Slot()
    def _start_queue(self) -> None:
        self.statusBar().clearMessage()
        self.queue.start(ffmpeg_path=self.config.sync.environment.ffmpeg_path)

    def _selected_ids(self) -> list[str]:
        return [job.id for job in self.model.jobs_for_rows(self.table.selected_rows())]

    @Slot()
    def _remove_selected(self) -> None:
        removed = self.queue.remove(self._selected_ids())
        if not removed:
            self.statusBar().showMessage(
                "Running jobs must be cancelled before they can be removed", 5000
            )

    @Slot()
    def _retry_selected(self) -> None:
        self.queue.retry(
            self._selected_ids(), ffmpeg_path=self.config.sync.environment.ffmpeg_path
        )

    @Slot()
    def _cancel_selected(self) -> None:
        jobs = self.model.jobs_for_rows(self.table.selected_rows())
        running = [job for job in jobs if job.status is JobStatus.RUNNING]
        # With nothing running selected, treat the button as "cancel everything".
        if not running:
            self.queue.cancel_all()
            return
        for job in running:
            self.queue.cancel(job.id)

    @Slot()
    def _clear_finished(self) -> None:
        self.queue.clear_finished()

    @Slot()
    def _show_history(self) -> None:
        dialog = HistoryDialog(self.store, self.config.history_limit, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            jobs = dialog.jobs()
            if dialog.action == "rerun":
                self._rerun_with_reference(jobs)
            elif dialog.action == "use_subtitle":
                self._use_synced_subtitle(jobs[0])
            else:
                self._queue_jobs(jobs, "Requeued")

    def _choose_references(
        self, jobs: list[SyncJob], *, rerun: bool = False
    ) -> dict[str, ReferenceTrack | None] | None:
        dialog = ReferenceDialog(jobs, self.queue.tracks_for, self, rerun=rerun)
        picks = dialog.picks() if dialog.exec() == QDialog.DialogCode.Accepted else None
        dialog.deleteLater()
        return picks

    def _review_queue_references(self, jobs: list[SyncJob]) -> None:
        expected = {job.id: job.status for job in jobs}
        if (picks := self._choose_references(jobs)) is None:
            return
        changed = self.queue.set_references(picks, expected=expected)
        message = f"Updated {changed} references"
        if changed < len(picks):
            message += f" · {len(picks) - changed} jobs no longer editable"
        self.statusBar().showMessage(message, 6000)

    def _rerun_with_reference(self, completed: list[SyncJob]) -> None:
        reserved = [job.effective_output for job in self.queue.snapshot()]
        try:
            jobs = run_off_thread(lambda: rerun_jobs(completed, reserved))
        except OSError as exc:
            QMessageBox.warning(self, "Rerun with another track", str(exc))
            return
        if (picks := self._choose_references(jobs, rerun=True)) is None:
            return
        for job in jobs:
            job.reference_track = picks[job.id]
        self._queue_jobs(jobs, "Queued")

    def _use_synced_subtitle(self, completed: SyncJob) -> None:
        output = completed.effective_output
        if not run_off_thread(output.is_file):
            QMessageBox.information(
                self,
                "Use synced subtitle as reference",
                f"Synced subtitle is missing.\n{output}",
            )
            return
        self._run_add_job_dialog(self._build_add_job_dialog(reference=output))

    @Slot()
    def _show_settings(self) -> None:
        dialog = SettingsDialog(
            self.config, self, clear_sync_cache=self.queue.clear_speech_cache
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        updated = dialog.config()
        # The queue holds a reference to this object, so mutate rather than
        # rebind; concurrency then takes effect on the next scheduling pass.
        self.config.sync = updated.sync
        self.config.theme = updated.theme
        apply_theme(self.config.theme)
        self.config.concurrency = updated.concurrency
        self.config.match_threshold = updated.match_threshold
        self.config.recursive_scan = updated.recursive_scan
        self.config.output_suffix = updated.output_suffix
        self.config.speech_cache_enabled = updated.speech_cache_enabled
        self.config.history_limit = updated.history_limit
        self.config.log_level = updated.log_level
        self.config.log_retention_days = updated.log_retention_days
        logger.set_level(updated.log_level)
        logger.set_retention(updated.log_retention_days)
        self.cache.enabled = updated.speech_cache_enabled
        try:
            self.config.save()
        except OSError as exc:
            QMessageBox.warning(self, "Settings", f"Could not save settings: {exc}")
        self._update_ffmpeg_status()

    # -- status ----------------------------------------------------------

    def _update_actions(self) -> None:
        counts = self.queue.counts()
        selected = self.model.jobs_for_rows(self.table.selected_rows())
        self.start_action.setEnabled(counts.waiting_for_start > 0)
        self.stop_action.setEnabled(
            counts.draining and bool(counts.running or counts.scheduled)
        )
        self.cancel_action.setEnabled(counts.running > 0)
        self.remove_action.setEnabled(bool(selected))
        self.retry_action.setEnabled(any(job.status.is_retryable for job in selected))
        self.clear_action.setEnabled(
            any(job.status.is_terminal for job in self.queue.snapshot())
        )
        self.open_folder_action.setEnabled(bool(selected))
        completed = len(selected) == 1 and selected[0].status is JobStatus.SUCCEEDED
        self.open_subtitle_action.setEnabled(completed)
        self.preview_timing_action.setEnabled(completed)
        self.result_actions.setVisible(completed)

    def _update_status(self) -> None:
        counts = self.queue.counts()
        waiting = counts.waiting_for_start
        ready = counts.scheduled if counts.draining else counts.ready
        parts = [
            f"{ready} ready",
            f"{counts.running} running",
            f"{counts.succeeded} done",
        ]
        if not counts.draining and counts.running:
            parts.insert(0, "Stopping after current jobs")
        elif (
            counts.scheduled
            and counts.scheduled == counts.probing
            and not counts.running
        ):
            parts.insert(0, "Reading reference tracks")
        if waiting:
            if counts.draining or counts.running:
                parts.insert(0, f"{waiting} waiting for Start queue")
            else:
                parts[0] += " · Click Start queue"
        if counts.failed:
            parts.append(f"{counts.failed} failed")
        if counts.skipped:
            parts.append(f"{counts.skipped} low quality")
        if counts.cancelled:
            parts.append(f"{counts.cancelled} cancelled")
        if remaining := self._estimate_remaining(counts):
            parts.append(remaining)
        self.queue_label.setText("   -   ".join(parts))

    def _estimate_remaining(self, counts: QueueCounts) -> str:
        """A rough time-left figure, from how fast this batch is actually going."""
        if self._batch_started is None:
            return ""
        completed = counts.finished - self._batch_baseline
        outstanding = counts.scheduled + counts.running
        if completed < _MIN_SAMPLES_FOR_ETA or not outstanding:
            return ""
        elapsed = time.monotonic() - self._batch_started
        seconds = (elapsed / completed) * outstanding
        if seconds < 90:
            return f"~{seconds:.0f}s left"
        return f"~{seconds / 60:.0f} min left"

    def _update_ffmpeg_status(self) -> None:
        self.ffmpeg_label.refresh(self.config.sync.environment.ffmpeg_path)

    # -- lifecycle -------------------------------------------------------

    def _restore_window_state(self) -> None:
        geometry = self.settings.value("window/geometry")
        state = self.settings.value("window/state")
        splitter = self.settings.value("window/splitter")
        if isinstance(geometry, QByteArray):
            self.restoreGeometry(geometry)
        if isinstance(state, QByteArray):
            self.restoreState(state)
        # QMainWindow.saveState covers toolbars and docks, not the central
        # widget, so the log pane would otherwise reset on every launch.
        if isinstance(splitter, QByteArray):
            self.splitter.restoreState(splitter)

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.queue.is_running:
            answer = QMessageBox.question(
                self,
                "Sync in progress",
                "Jobs are still running. Cancel them and quit?",
            )
            if answer is not QMessageBox.StandardButton.Yes:
                event.ignore()
                return
        self.settings.setValue("window/geometry", self.saveGeometry())
        self.settings.setValue("window/state", self.saveState())
        self.settings.setValue("window/splitter", self.splitter.saveState())
        # Stop callbacks before tearing down, so no signal reaches a dead widget.
        self.bridge.detach()
        # Stopping running workers can take a few seconds; hidden, the window
        # is not left on screen looking hung while it waits.
        self.hide()
        self.queue.shutdown()
        self.store.prune_history(self.config.history_limit)
        self.store.close()
        super().closeEvent(event)
