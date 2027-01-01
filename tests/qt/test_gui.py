"""The Qt layer, focused on the seam between it and the core.

Anything testable without Qt belongs in tests/core; these cover the parts that
only exist because there is a UI - table rendering, the review dialog, and the
cross-thread bridge.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
import threading

from PySide6.QtCore import QMimeData, QPointF, QSettings, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QDropEvent, QIcon
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QMenu,
    QMessageBox,
    QPushButton,
    QToolBar,
    QToolButton,
    QWidget,
)
import pytest

from subsyncr.core.config import Theme
from subsyncr.core.embedded import Track
from subsyncr.core.engines import EngineId
from subsyncr.core.models import (
    JobStatus,
    OutputPolicy,
    ReferenceKind,
    ReferenceTrack,
    SyncJob,
    SyncOptions,
    SyncResult,
)
from subsyncr.core.queue import SyncQueue
from subsyncr.qt.add_job import AddJobDialog
from subsyncr.qt.history_view import HistoryDialog
from subsyncr.qt.main_window import MainWindow
from subsyncr.qt.match_view import (
    COLUMN_INCLUDE as MATCH_INCLUDE,
    COLUMN_NOTES as MATCH_NOTES,
    COLUMN_TRACK as MATCH_TRACK,
    AssignDialog,
    BatchMatchDialog,
)
from subsyncr.qt.queue_view import (
    COLUMN_ENGINE,
    COLUMN_LANGUAGE,
    COLUMN_PROGRESS,
    COLUMN_RESULT,
    COLUMN_RUN,
    COLUMN_STATUS,
    COLUMN_SUBTITLE,
    COLUMN_TRACK,
    ROLE_PROGRESS,
    JobTableModel,
)
from subsyncr.qt.reference_view import ReferenceDialog
from subsyncr.qt.settings_view import SettingsDialog
from subsyncr.qt.timing_preview import TimingPreviewDialog


@pytest.fixture
def window(qtbot) -> Iterator[MainWindow]:
    instance = MainWindow(settings=QSettings("SubSyncr-tests", "gui"))
    qtbot.addWidget(instance)
    yield instance
    instance.bridge.detach()
    instance.queue.shutdown()
    instance.store.close()


def test_window_starts_empty(window: MainWindow) -> None:
    assert window.model.rowCount() == 0
    assert "0 ready" in window.queue_label.text()


def test_queued_jobs_appear_in_the_table(
    window: MainWindow, make_job: Callable[..., SyncJob]
) -> None:
    window.queue.add([make_job("Show.S01E01"), make_job("Show.S01E02")])
    assert window.model.rowCount() == 2
    assert "2 ready" in window.queue_label.text()


def test_table_renders_job_detail(
    window: MainWindow, make_job: Callable[..., SyncJob]
) -> None:
    job = make_job("Show.S01E01")
    job.language = "en"
    window.queue.add([job])
    model = window.model
    assert model.data(model.index(0, COLUMN_STATUS)) == "Queued"
    assert model.data(model.index(0, COLUMN_SUBTITLE)) == "Show.S01E01.en.srt"
    assert model.data(model.index(0, COLUMN_LANGUAGE)) == "en"


def test_unchecking_run_disables_the_job(
    window: MainWindow, make_job: Callable[..., SyncJob]
) -> None:
    job = make_job("Show.S01E01")
    window.queue.add([job])
    model = window.model
    assert model.setData(
        model.index(0, COLUMN_RUN),
        Qt.CheckState.Unchecked,
        Qt.ItemDataRole.CheckStateRole,
    )
    assert window.queue.find(job.id).enabled is False  # type: ignore[union-attr]
    assert "0 ready" in window.queue_label.text()


def test_finished_job_shows_offset_and_duration(
    window: MainWindow, make_job: Callable[..., SyncJob]
) -> None:
    job = make_job("Show.S01E01")
    window.queue.add([job])
    job.status = JobStatus.SUCCEEDED
    job.result = SyncResult(
        status=JobStatus.SUCCEEDED, offset_seconds=-2.5, duration_seconds=3.25
    )
    model = window.model
    assert "offset -2.500s" in str(model.data(model.index(0, COLUMN_RESULT)))
    # Status already names the outcome, so this column reports the cost instead.
    assert model.data(model.index(0, COLUMN_PROGRESS)) == "3.2s"


def test_open_synced_subtitle_uses_the_saved_path(
    window: MainWindow,
    make_job: Callable[..., SyncJob],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = make_job("Show.S01E01")
    window.queue.add([job])
    window.table.selectRow(0)
    assert not window.open_subtitle_action.isEnabled()

    job.status = JobStatus.SUCCEEDED
    job.effective_output.touch()
    opened: list[Path] = []

    def open_url(url: QUrl) -> bool:
        opened.append(Path(url.toLocalFile()))
        return True

    monkeypatch.setattr(QDesktopServices, "openUrl", open_url)
    window._update_actions()
    window.open_subtitle_action.trigger()
    assert opened == [job.effective_output]


def test_preview_timing_opens_from_queue_and_history(
    window: MainWindow,
    make_job: Callable[..., SyncJob],
    monkeypatch: pytest.MonkeyPatch,
    qtbot,
) -> None:
    job = make_job()
    job.subtitle_path.write_text(
        "1\n00:00:02,000 --> 00:00:03,000\nA subtitle cue.\n", encoding="utf-8"
    )
    job.effective_output.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nA subtitle cue.\n", encoding="utf-8"
    )
    window.queue.add([job])
    window.table.selectRow(0)
    assert not window.preview_timing_action.isEnabled()
    assert window.result_actions.isHidden()

    job.status = JobStatus.SUCCEEDED
    window.store.record(job, SyncResult(status=JobStatus.SUCCEEDED))
    window._update_actions()
    previews: list[str] = []

    def preview(dialog: TimingPreviewDialog) -> int:
        table = dialog.table
        assert table.rowCount() == 1
        before, after, shift = (table.item(0, column) for column in (1, 2, 3))
        assert before is not None and after is not None and shift is not None
        assert before.text() == "0:00:02.000 → 0:00:03.000"
        assert after.text() == "0:00:01.000 → 0:00:02.000"
        previews.append(shift.text())
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(TimingPreviewDialog, "exec", preview)
    assert not window.result_actions.isHidden()
    buttons = {
        button.defaultAction(): button
        for button in window.result_actions.findChildren(QToolButton)
    }
    buttons[window.preview_timing_action].click()
    opened: list[Path] = []

    def open_folder(url: QUrl) -> bool:
        opened.append(Path(url.toLocalFile()))
        return True

    monkeypatch.setattr(QDesktopServices, "openUrl", open_folder)
    buttons[window.open_folder_action].click()
    assert opened == [job.effective_output.parent]
    window.table.clearSelection()
    assert window.result_actions.isHidden()
    history = HistoryDialog(window.store, window.config.history_limit, window)
    qtbot.addWidget(history)
    history.table.selectRow(0)
    history._preview.click()
    assert previews == ["-1.000 s", "-1.000 s"]


def test_low_quality_result_is_not_shown_as_success(
    window: MainWindow, make_job: Callable[..., SyncJob]
) -> None:
    job = make_job("Show.S01E01")
    window.queue.add([job])
    job.status = JobStatus.SKIPPED_LOW_QUALITY
    job.result = SyncResult(
        status=JobStatus.SKIPPED_LOW_QUALITY, quality_reasons=["score 1.0 < 5.0"]
    )
    model = window.model
    assert model.data(model.index(0, COLUMN_STATUS)) == "Low quality"
    assert "unmodified" in str(model.data(model.index(0, COLUMN_RESULT)))


def test_actions_track_selection_and_state(
    window: MainWindow, make_job: Callable[..., SyncJob]
) -> None:
    assert window.start_action.isEnabled() is False
    window.queue.add([make_job("Show.S01E01")])
    assert window.start_action.isEnabled() is True
    assert window.stop_action.isEnabled() is False
    assert window.remove_action.isEnabled() is False
    window.table.selectRow(0)
    assert window.remove_action.isEnabled() is True


def test_queue_can_stop_while_waiting_for_reference_tracks(
    window: MainWindow,
    make_job: Callable[..., SyncJob],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(window.queue, "_resolve_in_background", lambda: None)
    monkeypatch.setattr(window.queue, "_ensure_workers", lambda: None)
    window._queue_jobs([make_job("Show.S01E01")], "Queued")

    window.start_action.trigger()
    assert "Reading reference tracks" in window.queue_label.text()
    assert not window.statusBar().currentMessage()
    assert not window.start_action.isEnabled()
    assert window.stop_action.isEnabled()

    window.stop_action.trigger()
    assert "Click Start queue" in window.queue_label.text()
    assert window.start_action.isEnabled()
    assert not window.stop_action.isEnabled()


def test_bridge_delivers_worker_thread_events_to_the_gui(
    window: MainWindow, make_job: Callable[..., SyncJob], qtbot
) -> None:
    """The one thing the bridge exists for: cross-thread signal marshalling."""
    job = make_job("Show.S01E01")
    window.queue.add([job])
    received: list[str] = []
    window.bridge.logs.connect(
        lambda entries: received.extend(message for _, _, message in entries)
    )

    def emit_from_worker() -> None:
        callbacks = window.queue.callbacks
        assert callbacks.log is not None
        callbacks.log(job.id, "INFO", "from another thread")

    with qtbot.waitSignal(window.bridge.logs, timeout=3000):
        threading.Thread(target=emit_from_worker).start()
    assert received == ["from another thread"]
    assert "from another thread" in window.log.toPlainText()


def test_bridge_batches_a_flood_of_worker_events(
    window: MainWindow, make_job: Callable[..., SyncJob], qtbot
) -> None:
    """Hundreds of worker events cost a handful of GUI passes, not hundreds.

    One pass per event is what left the window Not Responding mid-batch.
    """
    jobs = [make_job(f"Show.S01E{n:02}") for n in range(1, 31)]
    window.queue.add(jobs)
    deliveries: list[None] = []
    window.bridge.flushed.connect(lambda: deliveries.append(None))
    callbacks = window.queue.callbacks
    assert callbacks.progress is not None and callbacks.log is not None
    assert callbacks.job_changed is not None

    def flood() -> None:
        for step in range(20):
            for job in jobs:
                callbacks.progress(job.id, step / 20, "Extracting speech")  # type: ignore[misc]
                callbacks.log(job.id, "INFO", f"line {step}")  # type: ignore[misc]
            callbacks.job_changed(jobs[step])  # type: ignore[misc]

    worker = threading.Thread(target=flood)
    worker.start()
    worker.join()
    qtbot.waitUntil(lambda: window.log.toPlainText().count("line 19") == 30)
    # 1200 events; a few deliveries at most, however the timer lands.
    assert 1 <= len(deliveries) <= 5
    assert window.log.document().blockCount() == 600


def test_queue_columns_measure_only_visible_rows(window: MainWindow) -> None:
    """Measuring every row per change cost ~140 ms a tick at 1000 jobs."""
    assert window.table.horizontalHeader().resizeContentsPrecision() == 0


def test_a_group_finishing_keeps_the_selection(
    window: MainWindow, make_job: Callable[..., SyncJob]
) -> None:
    window.queue.add([make_job("Show.S01E01"), make_job("Show.S01E02")])
    window.table.selectRow(1)
    window.model.refresh()  # What a finished group triggers: same rows.
    assert window.table.selected_rows() == [1]


def test_detach_stops_forwarding(
    window: MainWindow, make_job: Callable[..., SyncJob]
) -> None:
    """A closing window must not be signalled by a still-draining queue."""
    window.bridge.detach()
    assert window.queue.callbacks.log is None


def test_match_dialog_builds_grouped_jobs(
    qtbot, media_tree: Callable[..., Path], window: MainWindow
) -> None:
    folder = media_tree(
        [
            "Show.S01E01.mkv",
            "Show.S01E01.en.srt",
            "Show.S01E01.es.srt",
            "Show.S01E02.mkv",
            "Show.S01E02.en.srt",
        ]
    )
    dialog = BatchMatchDialog(window.config.sync, parent=window)
    qtbot.addWidget(dialog)
    dialog.video_folder.set_text(str(folder))
    dialog.scan()

    assert dialog.table.rowCount() == 3
    jobs = dialog.jobs()
    assert len(jobs) == 3
    # Two videos, so two speech-cache groups.
    assert len({job.group_key for job in jobs}) == 2


def test_match_dialog_excludes_deselected_rows(
    qtbot, media_tree: Callable[..., Path], window: MainWindow
) -> None:
    folder = media_tree(["Show.S01E01.mkv", "Show.S01E01.en.srt"])
    dialog = BatchMatchDialog(window.config.sync, parent=window)
    qtbot.addWidget(dialog)
    dialog.video_folder.set_text(str(folder))
    dialog.scan()
    assert len(dialog.jobs()) == 1
    dialog._set_include_all(False)
    assert dialog.jobs() == []


def test_match_dialog_cannot_queue_an_unmatched_video(
    qtbot, media_tree: Callable[..., Path], window: MainWindow
) -> None:
    folder = media_tree(["Show.S01E01.mkv"])
    dialog = BatchMatchDialog(window.config.sync, parent=window)
    qtbot.addWidget(dialog)
    dialog.video_folder.set_text(str(folder))
    dialog.scan()
    assert dialog.jobs() == []
    assert dialog._ok_button.isEnabled() is False


def test_match_dialog_clears_stale_scan_results(
    qtbot, media_tree, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = media_tree(["Show.S01E01.mkv", "Show.S01E01.en.srt"])
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr(
        QMessageBox, "information", lambda *args: QMessageBox.StandardButton.Ok
    )
    dialog = BatchMatchDialog(SyncOptions(), video_folder=str(folder))
    qtbot.addWidget(dialog)
    dialog.scan()
    assert dialog._ok_button.isEnabled()

    dialog.threshold.setValue(dialog.threshold.value() - 1)
    assert not dialog._ok_button.isEnabled()
    assert dialog.jobs() == []
    dialog.scan()
    assert dialog._ok_button.isEnabled()

    dialog.video_folder.set_text(str(empty))
    assert not dialog._ok_button.isEnabled()
    dialog.scan()
    assert dialog.table.rowCount() == 0
    assert dialog.jobs() == []
    assert "No video references found" in dialog.summary.text()


def test_match_review_warns_about_tools_and_names_conflicting_destinations(
    qtbot, media_tree, tmp_path: Path
) -> None:
    folder = media_tree(
        ["Show.mkv", "Show.en.srt", "Show.en.synced.srt", "Other.mkv", "Other.srt"]
    )
    options = SyncOptions()
    options.environment.ffmpeg_path = str(tmp_path / "missing-tools")
    dialog = BatchMatchDialog(options, video_folder=str(folder))
    qtbot.addWidget(dialog)
    dialog.scan()
    assert "Set the FFmpeg folder in Settings" in dialog.summary.text()
    assert not dialog._ok_button.isEnabled()
    row = next(
        index
        for index in range(dialog.table.rowCount())
        if (note := dialog.table.item(index, MATCH_NOTES)) is not None
        and "Show.en.synced.srt" in note.text()
    )
    include = dialog.table.item(row, MATCH_INCLUDE)
    assert include is not None
    include.setCheckState(Qt.CheckState.Unchecked)
    assert dialog._ok_button.isEnabled()
    assert [job.subtitle_path.name for job in dialog.jobs()] == ["Other.srt"]
    (folder / "Other.synced.srt").touch()
    dialog._ok_button.click()
    assert not dialog._ok_button.isEnabled()


def test_add_job_warns_about_tools_and_rechecks_edited_output(
    qtbot, media_tree, tmp_path: Path
) -> None:
    folder = media_tree(["Show.mkv", "Show.en.srt", "Show.srt", "Existing.srt"])
    options = SyncOptions()
    options.environment.ffmpeg_path = str(tmp_path / "missing-tools")
    dialog = AddJobDialog(options)
    qtbot.addWidget(dialog)
    dialog.reference.set_text(str(folder / "Show.mkv"))
    dialog.subtitles.add_paths([folder / "Show.en.srt"])
    assert "Set the FFmpeg folder in Settings" in dialog.hint.text()
    dialog.reference.set_text(str(folder / "Show.srt"))
    assert "FFmpeg" not in dialog.hint.text()

    dialog.output.setText(str(folder / "Existing.srt"))
    assert "Output already exists" in dialog.hint.text()
    assert not dialog._ok.isEnabled()
    dialog.replace.setChecked(True)
    assert dialog._ok.isEnabled()


def _add_job_with(qtbot, reference: Path, *subtitles: Path, **files) -> AddJobDialog:
    options = SyncOptions()
    for name, value in files.items():
        setattr(options.files, name, value)
    dialog = AddJobDialog(options)
    qtbot.addWidget(dialog)
    dialog.reference.set_text(str(reference))
    dialog.subtitles.add_paths(subtitles)
    return dialog


def test_add_job_queues_every_subtitle_against_one_video(
    qtbot, media_tree, window: MainWindow, monkeypatch
) -> None:
    video = media_tree(["Show.mkv"]) / "Show.mkv"
    first = media_tree(["Show.en.srt"], subfolder="a") / "Show.en.srt"
    second = media_tree(["Other.es.srt"], subfolder="b") / "Other.es.srt"
    dialog = window._build_add_job_dialog(reference=video)
    qtbot.addWidget(dialog)
    dialog.subtitles.add_paths([first, second])
    assert dialog._ok.isEnabled()
    assert dialog._ok.text() == "Queue 2 jobs"

    monkeypatch.setattr(dialog, "exec", lambda: AddJobDialog.DialogCode.Accepted)
    window._run_add_job_dialog(dialog)
    jobs = window.queue.snapshot()
    assert [job.subtitle_path for job in jobs] == [first, second]
    assert {job.reference_path for job in jobs} == {video}
    assert len({job.group_key for job in jobs}) == 1
    assert [job.language for job in jobs] == ["en", "es"]


def test_subtitle_picker_accumulates_and_removes(
    qtbot, media_tree, monkeypatch
) -> None:
    folder = media_tree(["Show.mkv", "a.srt", "b.srt", "c.srt"])
    dialog = _add_job_with(qtbot, folder / "Show.mkv")
    picks = [["a.srt", "b.srt"], ["b.srt", "c.srt"], []]
    monkeypatch.setattr(
        QFileDialog,
        "getOpenFileNames",
        lambda *args: ([str(folder / name) for name in picks.pop(0)], ""),
    )
    for _ in range(3):
        dialog.subtitles.add_button.click()
    assert [path.name for path in dialog.subtitles.paths()] == [
        "a.srt",
        "b.srt",
        "c.srt",
    ]

    dialog.subtitles.list.item(0).setSelected(True)
    dialog.subtitles.list.item(2).setSelected(True)
    dialog.subtitles.remove_button.click()
    assert dialog.subtitles.paths() == [folder / "b.srt"]
    assert dialog.subtitles.list.item(0).text() == "b.srt"
    dialog.subtitles.list.item(0).setSelected(True)
    dialog.subtitles.remove_button.click()
    assert not dialog._ok.isEnabled()
    assert not dialog.subtitles.remove_button.isEnabled()


def test_add_job_output_is_only_editable_for_one_subtitle(qtbot, media_tree) -> None:
    folder = media_tree(["Show.mkv", "a.srt", "b.srt"])
    dialog = _add_job_with(qtbot, folder / "Show.mkv", folder / "a.srt")
    dialog.output.clear()
    qtbot.keyClicks(dialog.output, str(folder / "mine.srt"))
    assert dialog.jobs()[0].output_path == folder / "mine.srt"

    dialog.subtitles.add_paths([folder / "b.srt"])
    assert not dialog.output.isEnabled()
    assert [job.output_path.name for job in dialog.jobs()] == [
        "a.synced.srt",
        "b.synced.srt",
    ]
    assert "a.synced.srt" in dialog.subtitles.list.item(0).toolTip()

    dialog.subtitles.list.item(1).setSelected(True)
    dialog.subtitles.remove_selected()
    assert dialog.output.isEnabled()
    assert dialog.output.text() == str(folder / "a.synced.srt")


def test_add_job_output_follows_settings(qtbot, media_tree) -> None:
    videos = media_tree(["One.mkv", "Two.mkv"], subfolder="videos")
    subtitle = media_tree(["a.en.srt"], subfolder="subs") / "a.en.srt"
    dialog = _add_job_with(
        qtbot, videos / "One.mkv", subtitle, output_policy=OutputPolicy.VIDEO_NAME
    )
    assert dialog.output.text() == str(videos / "One.en.srt")
    dialog.reference.set_text(str(videos / "Two.mkv"))
    assert dialog.output.text() == str(videos / "Two.en.srt")
    assert dialog.jobs()[0].output_path == videos / "Two.en.srt"

    beside = _add_job_with(
        qtbot, videos / "One.mkv", subtitle, output_policy=OutputPolicy.BESIDE_VIDEO
    )
    assert beside.output.text() == str(videos / "a.en.synced.srt")

    overwrite = _add_job_with(
        qtbot, videos / "One.mkv", subtitle, output_policy=OutputPolicy.OVERWRITE
    )
    assert overwrite.overwrite.isChecked()
    assert overwrite.backup.isEnabled()
    assert not overwrite.output.isEnabled()
    assert overwrite._ok.isEnabled()
    assert overwrite.jobs()[0].effective_output == subtitle
    overwrite.overwrite.setChecked(False)
    assert overwrite.jobs()[0].effective_output.name == "a.en.synced.srt"


def test_add_job_blocks_colliding_and_existing_outputs(qtbot, media_tree) -> None:
    folder = media_tree(["Show.mkv", "a.en.srt", "b.en.srt", "c.srt", "c.synced.srt"])
    colliding = _add_job_with(
        qtbot,
        folder / "Show.mkv",
        folder / "a.en.srt",
        folder / "b.en.srt",
        output_policy=OutputPolicy.VIDEO_NAME,
    )
    assert not colliding._ok.isEnabled()
    assert "another selected subtitle" in colliding.hint.text()
    assert "and 1 more" in colliding.hint.text()

    existing = _add_job_with(
        qtbot, folder / "Show.mkv", folder / "a.en.srt", folder / "c.srt"
    )
    assert not existing._ok.isEnabled()
    assert "c.synced.srt" in existing.hint.text()
    existing.replace.setChecked(True)
    assert existing._ok.isEnabled()

    reference = _add_job_with(qtbot, folder / "a.en.srt", folder / "a.en.srt")
    reference.overwrite.setChecked(True)
    assert not reference._ok.isEnabled()
    assert "overwrite the reference" in reference.hint.text()


def test_uncertain_match_filter_preserves_queue_selection(qtbot, media_tree) -> None:
    folder = media_tree(
        [
            "The Big Show 2020.mkv",
            "The Big Show 2020 Part One.srt",
            "The Big Show 2020 Part Two.srt",
            "Other.mkv",
            "Other.srt",
        ]
    )
    dialog = BatchMatchDialog(SyncOptions(), threshold=50, video_folder=str(folder))
    qtbot.addWidget(dialog)
    dialog.scan()
    jobs = [job.subtitle_path for job in dialog.jobs()]
    assert len(jobs) > 1
    dialog.review_filter.click()
    assert dialog.review_filter.text() == "Show all matches"
    visible_notes = [
        note.text()
        for index in range(dialog.table.rowCount())
        if not dialog.table.isRowHidden(index)
        and (note := dialog.table.item(index, MATCH_NOTES)) is not None
    ]
    assert 0 < len(visible_notes) < dialog.table.rowCount()
    assert all("runner-up" in note for note in visible_notes)
    assert [job.subtitle_path for job in dialog.jobs()] == jobs
    dialog.review_filter.click()
    assert all(
        not dialog.table.isRowHidden(index) for index in range(dialog.table.rowCount())
    )


def test_settings_round_trip(qtbot, window: MainWindow) -> None:
    dialog = SettingsDialog(window.config, parent=window)
    qtbot.addWidget(dialog)
    dialog.concurrency.setValue(4)
    dialog.vad.setCurrentText("auditok")
    dialog.split_penalty.toggle.setChecked(True)
    dialog.split_penalty.spin.setValue(6.0)
    dialog.output_suffix.setText("fixed")

    updated = dialog.config()
    assert updated.concurrency == 4
    assert updated.sync.ffsubsync.vad == "auditok"
    assert updated.sync.ffsubsync.split_penalty == 6.0
    # normalized() restores the leading dot.
    assert updated.output_suffix == ".fixed"


def test_settings_can_clear_saved_sync_timings(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = window.cache.directory / "saved.npz"
    saved.write_bytes(b"cached timings")
    staged = window.cache.stage()

    def click_clear(dialog: SettingsDialog) -> QDialog.DialogCode:
        button = next(
            button
            for button in dialog.findChildren(QPushButton)
            if button.text() == "Clear sync cache"
        )
        assert "stored" in dialog._cache_label.text()
        button.click()
        assert dialog._cache_label.text() == "Empty"
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(SettingsDialog, "exec", click_clear)
    window.settings_action.trigger()

    assert not saved.exists()
    assert staged.exists()


def test_settings_pgs_track_round_trip(qtbot, window: MainWindow) -> None:
    dialog = SettingsDialog(window.config, parent=window)
    qtbot.addWidget(dialog)
    assert dialog.pgs_stream.currentText() == "Auto"
    for shown, stored in ((" s:1 ", "s:1"), ("Off", ""), ("Auto", "auto")):
        dialog.pgs_stream.setCurrentText(shown)
        assert dialog.config().sync.ffsubsync.pgs_ref_stream == stored

    window.config.sync.ffsubsync.pgs_ref_stream = ""
    reopened = SettingsDialog(window.config, parent=window)
    qtbot.addWidget(reopened)
    assert reopened.pgs_stream.currentText() == "Off"


def test_settings_optional_values_stay_unset(qtbot, window: MainWindow) -> None:
    dialog = SettingsDialog(window.config, parent=window)
    qtbot.addWidget(dialog)
    assert dialog.config().sync.ffsubsync.split_penalty is None
    assert dialog.config().sync.ffsubsync.max_duration_seconds is None


def test_settings_theme_defaults_to_automatic(qtbot, window: MainWindow) -> None:
    dialog = SettingsDialog(window.config, parent=window)
    qtbot.addWidget(dialog)
    assert dialog.config().theme is Theme.AUTOMATIC


def test_settings_theme_choice_round_trips(qtbot, window: MainWindow) -> None:
    dialog = SettingsDialog(window.config, parent=window)
    qtbot.addWidget(dialog)
    dialog.theme.setCurrentIndex(dialog.theme.findData(Theme.DARK))
    assert dialog.config().theme is Theme.DARK


def test_settings_engine_choice_comes_back_as_the_enum(
    qtbot, window: MainWindow
) -> None:
    # Qt hands a StrEnum back as a bare str, which used to reach SyncOptions and
    # blow up the first time anything asked the engine for its .value.
    dialog = SettingsDialog(window.config, parent=window)
    qtbot.addWidget(dialog)
    dialog.engine.setCurrentIndex(dialog.engine.findData(EngineId.ALASS))

    sync = dialog.config().sync
    assert sync.engine is EngineId.ALASS
    assert sync.identity()["engine"] == "alass"


def test_settings_fallback_chain_drops_the_active_engine(
    qtbot, window: MainWindow
) -> None:
    dialog = SettingsDialog(window.config, parent=window)
    qtbot.addWidget(dialog)
    dialog.engine.setCurrentIndex(dialog.engine.findData(EngineId.ALASS))
    active = next(
        dialog.fallback.item(index)
        for index in range(dialog.fallback.count())
        if dialog.fallback.item(index).data(Qt.ItemDataRole.UserRole) == EngineId.ALASS
    )
    assert not active.flags() & Qt.ItemFlag.ItemIsEnabled
    assert active.checkState() is Qt.CheckState.Unchecked
    for index in range(dialog.fallback.count()):
        dialog.fallback.item(index).setCheckState(Qt.CheckState.Checked)

    chain = dialog.config().sync.fallback_chain
    assert all(isinstance(engine, EngineId) for engine in chain)
    assert EngineId.ALASS not in chain
    assert EngineId.FFSUBSYNC in chain


def test_cancelling_settings_reverts_the_previewed_theme(
    qtbot, window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The offscreen QPA platform used for tests doesn't actually report color
    # scheme changes, so spy on apply_theme rather than styleHints().
    applied: list[Theme] = []
    monkeypatch.setattr("subsyncr.qt.settings_view.apply_theme", applied.append)

    dialog = SettingsDialog(window.config, parent=window)
    qtbot.addWidget(dialog)

    dialog.theme.setCurrentIndex(dialog.theme.findData(Theme.DARK))
    assert applied == [Theme.DARK]

    dialog.reject()
    assert applied == [Theme.DARK, Theme.AUTOMATIC]


def test_model_refresh_tracks_removals(
    window: MainWindow, make_job: Callable[..., SyncJob]
) -> None:
    jobs = [make_job("A"), make_job("B")]
    window.queue.add(jobs)
    assert window.model.rowCount() == 2
    window.queue.remove([jobs[0].id])
    assert window.model.rowCount() == 1
    assert window.model.data(window.model.index(0, COLUMN_SUBTITLE)) == "B.en.srt"


def test_touch_on_a_missing_job_is_harmless(window: MainWindow) -> None:
    model: JobTableModel = window.model
    model.touch("no such job")


def test_queue_is_a_real_sync_queue(window: MainWindow) -> None:
    assert isinstance(window.queue, SyncQueue)


def test_adding_jobs_leaves_the_queue_idle_for_review(
    window: MainWindow, make_job: Callable[..., SyncJob], monkeypatch
) -> None:
    started: list[bool] = []
    monkeypatch.setattr(window.queue, "start", lambda: started.append(True))
    window._queue_jobs([make_job("Show.S01E01")], "Queued")
    assert started == []
    assert window.model.rowCount() == 1
    assert window.start_action.isEnabled()


def test_status_bar_reports_group_count_on_add(
    window: MainWindow, make_job: Callable[..., SyncJob], monkeypatch
) -> None:
    monkeypatch.setattr(window.queue, "start", lambda: None)
    window._queue_jobs([make_job("A"), make_job("B")], "Queued")
    assert "2 jobs across 2 references" in window.statusBar().currentMessage()
    assert "Click Start queue" in window.queue_label.text()


def test_no_estimate_before_enough_samples(window: MainWindow) -> None:
    """An ETA from one data point is noise, so none is shown."""
    from subsyncr.core.queue import QueueCounts

    window._batch_started = None
    assert window._estimate_remaining(QueueCounts(ready=5)) == ""


def test_fast_mode_applies_to_the_batch_only(
    qtbot, media_tree: Callable[..., Path], window: MainWindow
) -> None:
    """A per-batch choice must not quietly rewrite the saved settings."""
    folder = media_tree(["Show.S01E01.mkv", "Show.S01E01.en.srt"])
    dialog = BatchMatchDialog(window.config.sync, parent=window)
    qtbot.addWidget(dialog)
    dialog.video_folder.set_text(str(folder))
    dialog.scan()

    assert dialog.jobs()[0].options.ffsubsync.multi_segment_sync is False
    dialog.fast_mode.setChecked(True)
    assert dialog.jobs()[0].options.ffsubsync.multi_segment_sync is True
    # The shared settings object is untouched.
    assert window.config.sync.ffsubsync.multi_segment_sync is False


def test_dropping_files_opens_a_prefilled_review(
    qtbot, media_tree: Callable[..., Path], window: MainWindow, monkeypatch
) -> None:
    """Dropped files should land in the review grid, not a folder scan."""
    folder = media_tree(
        [
            "Show.S01E01.mkv",
            "Show.S01E02.mkv",
            "Show.S01E01.en.srt",
            "Show.S01E01.es.srt",
        ]
    )
    captured: list[BatchMatchDialog] = []
    monkeypatch.setattr(
        MainWindow, "_run_match_dialog", lambda self, dialog: captured.append(dialog)
    )
    window._match_dropped_files(sorted(folder.iterdir()))

    assert captured, "a review dialog should have been built"
    dialog = captured[0]
    qtbot.addWidget(dialog)
    assert dialog.table.rowCount() == 3
    assert dialog.subtitle_reference.isChecked() is False
    assert {job.reference_path.name for job in dialog.jobs()} == {"Show.S01E01.mkv"}


@pytest.mark.parametrize("video", ["Show.mkv", None])
def test_dropping_subtitles_for_one_video_opens_add_job(
    qtbot, media_tree, window: MainWindow, monkeypatch, video: str | None
) -> None:
    """With at most one video, names need not match for the pairing to be clear."""
    names = ["Unrelated name.srt", "other.es.srt"]
    folder = media_tree([*names, *([video] if video else [])])
    captured: list[AddJobDialog] = []
    monkeypatch.setattr(window, "_run_add_job_dialog", captured.append)
    window._match_dropped_files([folder / name for name in (*names, video) if name])

    dialog = captured[0]
    qtbot.addWidget(dialog)
    assert dialog.subtitles.paths() == [folder / name for name in names]
    assert dialog.reference.text() == (str(folder / video) if video else "")
    assert len(dialog.jobs()) == 2


def test_dropping_unusable_files_explains_itself(
    media_tree, window: MainWindow, monkeypatch
) -> None:
    folder = media_tree(["notes.txt"])
    shown: list[str] = []
    monkeypatch.setattr(
        "subsyncr.qt.main_window.QMessageBox.information",
        lambda *args, **kwargs: shown.append(args[2]),
    )
    window._match_dropped_files([folder / "notes.txt"])
    assert shown and "subtitle" in shown[0]


def test_a_video_dropped_with_a_subtitle_folder_keeps_both(
    qtbot, media_tree, window: MainWindow, monkeypatch
) -> None:
    video = media_tree(["Show.S01E01.mkv"]) / "Show.S01E01.mkv"
    folder = media_tree(["weird.srt", "odd.es.srt"], subfolder="subs")
    added: list[AddJobDialog] = []
    reviewed: list[BatchMatchDialog] = []
    monkeypatch.setattr(window, "_run_add_job_dialog", added.append)
    monkeypatch.setattr(window, "_run_match_dialog", reviewed.append)
    window._handle_dropped_paths([folder, video, folder / "weird.srt"])
    qtbot.addWidget(added[0])
    assert added[0].reference.text() == str(video)
    assert sorted(path.name for path in added[0].subtitles.paths()) == [
        "odd.es.srt",
        "weird.srt",
    ]

    # A whole season's subtitles go through the matcher instead.
    media_tree(["Show.S01E01.en.srt", "Show.S01E02.en.srt"], subfolder="subs")
    window._handle_dropped_paths([folder, video])
    qtbot.addWidget(reviewed[0])
    assert [job.subtitle_path.name for job in reviewed[0].jobs()] == [
        "Show.S01E01.en.srt"
    ]


def test_dropped_folders_are_all_used(
    qtbot, media_tree, window: MainWindow, monkeypatch
) -> None:
    videos = media_tree(["Show.S01E01.mkv", "Show.S01E02.mkv"], subfolder="videos")
    english = media_tree(["Show.S01E01.en.srt"], subfolder="english")
    spanish = media_tree(["Show.S01E02.es.srt"], subfolder="spanish")
    reviewed: list[BatchMatchDialog] = []
    monkeypatch.setattr(window, "_run_match_dialog", reviewed.append)
    window._handle_dropped_paths([english, videos, spanish])
    window._handle_dropped_paths([english, videos])
    for dialog in reviewed:
        qtbot.addWidget(dialog)
    assert [job.language for job in reviewed[0].jobs()] == ["en", "es"]
    # The video folder is recognised whichever order the two arrive in.
    assert reviewed[1].video_folder.text() == str(videos)
    assert reviewed[1].subtitle_folder.text() == str(english)
    assert len(reviewed[1].jobs()) == 1


def test_add_job_offers_subtitles_near_the_video(qtbot, media_tree) -> None:
    folder = media_tree(["Show.mkv", "Show.en.srt", "Subs/2_French.srt"])
    dialog = AddJobDialog(SyncOptions())
    qtbot.addWidget(dialog)
    dialog.reference.set_text(str(folder / "Show.mkv"))
    qtbot.waitUntil(lambda: not dialog.suggest.isHidden())
    assert "Add 2 matching subtitles" in dialog.suggest.text()
    # Only offered: nothing is added until it is clicked.
    assert dialog.subtitles.paths() == []
    dialog.suggest.click()
    assert {path.name for path in dialog.subtitles.paths()} == {
        "Show.en.srt",
        "2_French.srt",
    }
    assert dialog.suggest.isHidden()
    # A late answer about a previous video is ignored.
    dialog._show_nearby("elsewhere.mkv", [folder / "late.srt"])
    assert dialog.suggest.isHidden()


def test_subtitles_can_be_dropped_on_a_match_row(
    qtbot, media_tree, window: MainWindow
) -> None:
    folder = media_tree(["Alpha.mkv", "Beta.mkv", "q1.srt", "q2.srt", "notes.txt"])
    dialog = window._build_match_dialog()
    qtbot.addWidget(dialog)
    dialog.load_files([folder / "Alpha.mkv", folder / "Beta.mkv"], [])
    dialog.show()

    def drop(row: int, *names: str) -> bool:
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(folder / name)) for name in names])
        y = dialog.table.rowViewportPosition(row) + 3 if row >= 0 else 400
        event = QDropEvent(
            QPointF(5, y),
            Qt.DropAction.CopyAction,
            mime,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        event.ignore()
        dialog.table.dropEvent(event)
        return event.isAccepted()

    assert drop(1, "q1.srt", "q2.srt", "notes.txt")
    assert [(j.reference_path.name, j.subtitle_path.name) for j in dialog.jobs()] == [
        ("Beta.mkv", "q1.srt"),
        ("Beta.mkv", "q2.srt"),
    ]
    assert not drop(0, "notes.txt")
    assert dialog.table.rowCount() == 3


def test_files_can_be_dropped_on_add_job(qtbot, media_tree) -> None:
    folder = media_tree(["Show.S01E01.mkv", "a.srt", "Show.S01E02.srt", "notes.txt"])
    dialog = AddJobDialog(SyncOptions())
    qtbot.addWidget(dialog)

    def drop(*names: str) -> None:
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(folder / name)) for name in names])
        dialog.dropEvent(
            QDropEvent(
                QPointF(5, 5),
                Qt.DropAction.CopyAction,
                mime,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
        )

    drop("a.srt", "notes.txt")
    drop("Show.S01E01.mkv", "Show.S01E02.srt")
    assert dialog.reference.text() == str(folder / "Show.S01E01.mkv")
    assert [path.name for path in dialog.subtitles.paths()] == [
        "a.srt",
        "Show.S01E02.srt",
    ]
    # Worth a warning, but hand-picked files are still the user's call.
    assert "Check Show.S01E02.srt" in dialog.hint.text()
    assert dialog._ok.isEnabled()


def test_match_review_pairs_several_subtitles_with_one_video(
    qtbot, media_tree, window: MainWindow, monkeypatch
) -> None:
    folder = media_tree(
        ["Alpha.mkv", "Beta.mkv", "Beta.srt", "q1.en.srt", "q2.es.srt", "q3.fr.srt"]
    )
    dialog = window._build_match_dialog(video_folder=str(folder))
    qtbot.addWidget(dialog)
    dialog.scan()
    assert "3 subtitles matched nothing" in dialog.summary.text()
    assert not dialog._assign_button.isEnabled()
    dialog.table.selectRow(0)
    assert dialog._assign_button.isEnabled()

    def assign(picker: AssignDialog) -> int:
        for row in range(picker.list.count()):
            item = picker.list.item(row)
            item.setSelected("q3" not in item.text())
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(AssignDialog, "exec", assign)
    dialog._assign_button.click()

    def paired() -> list[tuple[str, str]]:
        return [
            (job.reference_path.name, job.subtitle_path.name) for job in dialog.jobs()
        ]

    assert sorted(paired()) == [
        ("Alpha.mkv", "q1.en.srt"),
        ("Alpha.mkv", "q2.es.srt"),
        ("Beta.mkv", "Beta.srt"),
    ]
    assert "1 subtitles matched nothing" in dialog.summary.text()

    # Browsing replaces the row's subtitle and adds the rest, without repeats.
    dialog.table.selectRow(2)
    monkeypatch.setattr(
        QFileDialog,
        "getOpenFileNames",
        lambda *args: ([str(folder / "Beta.srt"), str(folder / "q3.fr.srt")], ""),
    )
    dialog._choose_button.click()
    assert paired()[2:] == [("Beta.mkv", "Beta.srt"), ("Beta.mkv", "q3.fr.srt")]
    assert "matched nothing" not in dialog.summary.text()
    dialog._clear_button.click()
    assert "1 subtitles matched nothing" in dialog.summary.text()


def test_dropping_a_single_video_opens_add_job_prefilled(
    qtbot, media_tree: Callable[..., Path], window: MainWindow, monkeypatch
) -> None:
    """One video and nothing else is exactly the single-job case."""
    folder = media_tree(["Show.S01E01.mkv"])
    captured: list[AddJobDialog] = []
    monkeypatch.setattr(
        MainWindow, "_run_add_job_dialog", lambda self, dialog: captured.append(dialog)
    )
    window._match_dropped_files(sorted(folder.iterdir()))

    assert captured, "an Add job dialog should have been built"
    dialog = captured[0]
    qtbot.addWidget(dialog)
    assert dialog.reference.text() == str(folder / "Show.S01E01.mkv")
    assert dialog.subtitles.paths() == []


def test_dropping_a_single_subtitle_opens_add_job_prefilled(
    qtbot, media_tree: Callable[..., Path], window: MainWindow, monkeypatch
) -> None:
    """One subtitle and nothing else is exactly the single-job case."""
    folder = media_tree(["Show.S01E01.en.srt"])
    captured: list[AddJobDialog] = []
    monkeypatch.setattr(
        MainWindow, "_run_add_job_dialog", lambda self, dialog: captured.append(dialog)
    )
    window._match_dropped_files(sorted(folder.iterdir()))

    assert captured, "an Add job dialog should have been built"
    dialog = captured[0]
    qtbot.addWidget(dialog)
    assert dialog.subtitles.paths() == [folder / "Show.S01E01.en.srt"]
    assert dialog.reference.text() == ""


def test_dropping_multiple_videos_without_subtitles_opens_an_unmatched_review(
    qtbot, media_tree: Callable[..., Path], window: MainWindow, monkeypatch
) -> None:
    """No subtitles at all should not be a dead end for a multi-video drop."""
    folder = media_tree(["Show.S01E01.mkv", "Show.S01E02.mkv"])
    captured: list[BatchMatchDialog] = []
    monkeypatch.setattr(
        MainWindow, "_run_match_dialog", lambda self, dialog: captured.append(dialog)
    )
    window._match_dropped_files(sorted(folder.iterdir()))

    assert captured, "a review dialog should have been built"
    dialog = captured[0]
    qtbot.addWidget(dialog)
    assert dialog.table.rowCount() == 2
    assert dialog.jobs() == []


def test_subtitle_reference_mode_disables_fast_mode(qtbot, window: MainWindow) -> None:
    """Sampling audio makes no sense when the reference is a text file."""
    dialog = BatchMatchDialog(window.config.sync, parent=window)
    qtbot.addWidget(dialog)
    assert dialog.fast_mode.isEnabled() is True
    dialog.subtitle_reference.setChecked(True)
    assert dialog.fast_mode.isEnabled() is False


def test_fast_mode_only_available_when_ffsubsync_can_run(
    qtbot, window: MainWindow
) -> None:
    options = window.config.sync.copy()
    options.engine = EngineId.ALASS
    options.fallback_chain = ()
    single = AddJobDialog(options, fast_mode=True, parent=window)
    batch = BatchMatchDialog(options, fast_mode=True, parent=window)
    qtbot.addWidget(single)
    qtbot.addWidget(batch)
    assert not single.fast_mode.isEnabled()
    assert not batch.fast_mode.isEnabled()

    options.fallback_chain = (EngineId.FFSUBSYNC,)
    single_with_fallback = AddJobDialog(options, parent=window)
    batch_with_fallback = BatchMatchDialog(options, parent=window)
    qtbot.addWidget(single_with_fallback)
    qtbot.addWidget(batch_with_fallback)
    assert single_with_fallback.fast_mode.isEnabled()
    assert batch_with_fallback.fast_mode.isEnabled()

    single_with_fallback.reference.set_text("reference.srt")
    assert not single_with_fallback.fast_mode.isEnabled()
    single_with_fallback.reference.set_text("reference.mkv")
    assert single_with_fallback.fast_mode.isEnabled()


def test_dialog_engine_pick_reaches_the_jobs(
    qtbot, media_tree: Callable[..., Path], window: MainWindow
) -> None:
    folder = media_tree(["Show.S01E01.mkv", "Show.S01E01.en.srt"])
    options = window.config.sync.copy()
    options.engine = EngineId.FFSUBSYNC
    options.fallback_chain = (EngineId.ALASS,)

    batch = BatchMatchDialog(options, parent=window)
    qtbot.addWidget(batch)
    batch.video_folder.set_text(str(folder))
    batch.scan()
    batch.engine.set_engine(EngineId.ALASS)
    job = batch.jobs()[0]
    assert job.options.engine is EngineId.ALASS
    assert job.options.fallback_chain == ()

    single = AddJobDialog(options, parent=window)
    qtbot.addWidget(single)
    single.reference.set_text(str(folder / "Show.S01E01.mkv"))
    single.subtitles.add_paths([folder / "Show.S01E01.en.srt"])
    single.engine.set_engine(EngineId.LAPSE)
    assert single.jobs()[0].options.engine is EngineId.LAPSE
    # The template the dialogs were built from is untouched.
    assert options.engine is EngineId.FFSUBSYNC


def test_fast_mode_follows_the_dialog_engine(qtbot, window: MainWindow) -> None:
    options = window.config.sync.copy()
    options.engine = EngineId.FFSUBSYNC
    options.fallback_chain = ()
    for dialog in (
        AddJobDialog(options, parent=window),
        BatchMatchDialog(options, parent=window),
    ):
        qtbot.addWidget(dialog)
        assert dialog.fast_mode.isEnabled()
        dialog.engine.set_engine(EngineId.ALASS)
        assert not dialog.fast_mode.isEnabled()
        dialog.engine.set_engine(EngineId.FFSUBSYNC)
        assert dialog.fast_mode.isEnabled()


def test_accepted_engine_pick_becomes_the_default(
    qtbot, window: MainWindow, make_job: Callable[..., SyncJob], monkeypatch
) -> None:
    window.config.sync.engine = EngineId.FFSUBSYNC
    pair = make_job("Show.S01E01")
    dialog = window._build_add_job_dialog(
        reference=pair.reference_path, subtitles=[pair.subtitle_path]
    )
    qtbot.addWidget(dialog)
    dialog.engine.set_engine(EngineId.ALASS)
    monkeypatch.setattr(dialog, "exec", lambda: AddJobDialog.DialogCode.Accepted)
    monkeypatch.setattr(window, "_queue_jobs", lambda jobs, verb: None)
    window._run_add_job_dialog(dialog)
    assert window.config.sync.engine is EngineId.ALASS

    follow_up = window._build_add_job_dialog()
    qtbot.addWidget(follow_up)
    assert follow_up.engine.engine() is EngineId.ALASS


def test_engine_column_shows_the_engine_that_ran(
    window: MainWindow, make_job: Callable[..., SyncJob]
) -> None:
    job = make_job("Show.S01E01")
    job.options.engine = EngineId.FFSUBSYNC
    window.queue.add([job])
    model = window.model
    assert model.data(model.index(0, COLUMN_ENGINE)) == "ffsubsync"

    job.status = JobStatus.SUCCEEDED
    job.result = SyncResult(status=JobStatus.SUCCEEDED, engine=EngineId.ALASS)
    assert model.data(model.index(0, COLUMN_ENGINE)) == "alass"
    tip = model.data(model.index(0, COLUMN_ENGINE), Qt.ItemDataRole.ToolTipRole)
    assert "ffsubsync" in str(tip)


def test_match_actions_wait_for_pairings(
    qtbot, media_tree: Callable[..., Path], window: MainWindow
) -> None:
    dialog = BatchMatchDialog(window.config.sync, parent=window)
    qtbot.addWidget(dialog)
    assert not dialog._choose_button.isEnabled()
    assert not dialog._clear_button.isEnabled()
    assert not dialog._include_all_button.isEnabled()
    assert not dialog._exclude_all_button.isEnabled()

    folder = media_tree(["Show.S01E01.mkv", "Show.S01E01.en.srt"])
    dialog.load_files([folder / "Show.S01E01.mkv"], [folder / "Show.S01E01.en.srt"])
    assert dialog._exclude_all_button.isEnabled()
    dialog.table.selectRow(0)
    assert dialog._choose_button.isEnabled()
    assert dialog._clear_button.isEnabled()


def test_backup_checkbox_follows_overwrite(qtbot, window: MainWindow) -> None:
    dialog = AddJobDialog(window.config.sync, parent=window)
    qtbot.addWidget(dialog)
    assert dialog.backup.isEnabled() is False
    dialog.overwrite.setChecked(True)
    assert dialog.backup.isEnabled() is True
    assert dialog.backup.isChecked() is True


def test_toolbar_actions_all_carry_an_icon_and_a_tip(window: MainWindow) -> None:
    """Every one of these was a mismatched QStyle.StandardPixmap with no
    tooltip; two of them drew near-identical glyphs side by side."""
    actions = (
        window.match_action,
        window.add_action,
        window.remove_action,
        window.retry_action,
        window.clear_action,
        window.start_action,
        window.stop_action,
        window.cancel_action,
        window.history_action,
        window.settings_action,
    )
    for action in actions:
        assert not action.icon().isNull(), action.text()
        assert action.toolTip(), action.text()
        assert action.statusTip(), action.text()


def test_settings_stays_visible_in_the_toolbar_at_minimum_width(
    window: MainWindow,
) -> None:
    window.resize(960, 600)
    window.show()
    QApplication.processEvents()
    toolbar = window.findChild(QToolBar)
    assert toolbar is not None
    assert toolbar.widgetForAction(window.settings_action).isVisible()


def test_menu_bar_reuses_the_toolbar_actions(window: MainWindow) -> None:
    """Sharing the objects is what keeps enabled state in one place."""
    titles = [menu.title() for menu in window.menuBar().findChildren(QMenu)]
    assert titles == ["&File", "&Queue", "&Tools", "&Help"]
    queue_menu = next(
        menu
        for menu in window.menuBar().findChildren(QMenu)
        if menu.title() == "&Queue"
    )
    assert window.start_action in queue_menu.actions()


def test_no_widget_in_the_window_sets_a_stylesheet(window: MainWindow) -> None:
    """Under Fusion a QSS makes a container's children resolve colours from
    the stylesheet defaults rather than the palette, which inverts enabled
    and disabled text."""
    assert not window.styleSheet()
    for widget in window.findChildren(QWidget):
        assert not widget.styleSheet(), widget.objectName() or widget


def test_splitter_position_survives_a_restart(tmp_path: Path) -> None:
    """QMainWindow.saveState does not cover the central widget, so the log
    pane used to reset on every launch.

    Both windows are owned outright rather than taken from the fixture: this
    has to close one for real, and closing twice would tear the store down
    twice. An INI file keeps the test independent of registry permissions.
    """
    settings = QSettings(str(tmp_path / "splitter.ini"), QSettings.Format.IniFormat)

    first = MainWindow(settings=settings)
    first.resize(1000, 800)
    first.show()
    QApplication.processEvents()
    first.splitter.setSizes([700, 100])
    saved = first.splitter.sizes()
    first.close()

    second = MainWindow(settings=settings)
    try:
        second.show()
        QApplication.processEvents()
        restored = second.splitter.sizes()
        # Qt stores the split ratio; window chrome can change the available
        # pixel height when the second window is shown.
        assert restored[0] / sum(restored) == pytest.approx(
            saved[0] / sum(saved), abs=0.01
        )
    finally:
        second.close()
        settings.clear()


def test_status_column_offers_an_icon(
    window: MainWindow, make_job: Callable[..., SyncJob]
) -> None:
    window.queue.add([make_job("Show.S01E01")])
    model = window.model
    icon = model.data(model.index(0, COLUMN_STATUS), Qt.ItemDataRole.DecorationRole)
    assert isinstance(icon, QIcon)
    assert not icon.isNull()


def test_progress_role_is_only_set_while_running(
    window: MainWindow, make_job: Callable[..., SyncJob]
) -> None:
    job = make_job("Show.S01E01")
    window.queue.add([job])
    model = window.model
    index = model.index(0, COLUMN_PROGRESS)
    assert model.data(index, ROLE_PROGRESS) is None

    job.status = JobStatus.RUNNING
    job.progress = 0.5
    assert model.data(index, ROLE_PROGRESS) == 0.5


def test_settings_keeps_fast_mode_it_does_not_edit(qtbot, window: MainWindow) -> None:
    """The dialog has no fast-mode control, so it has to carry the saved
    value through rather than let the default overwrite it."""
    window.config.fast_mode = True
    dialog = SettingsDialog(window.config, parent=window)
    qtbot.addWidget(dialog)
    assert dialog.config().fast_mode is True


def _subtitle_reference_options(window: MainWindow, *chain: EngineId) -> SyncOptions:
    options = window.config.sync.copy()
    options.engine = EngineId.FFSUBSYNC
    options.fallback_chain = chain
    return options


def test_add_job_blocks_a_pair_no_engine_can_sync(
    qtbot, media_tree: Callable[..., Path], window: MainWindow
) -> None:
    folder = media_tree(["Show.S01E01.srt", "Show.S01E01.en.srt"])
    dialog = AddJobDialog(_subtitle_reference_options(window), parent=window)
    qtbot.addWidget(dialog)
    dialog.reference.set_text(str(folder / "Show.S01E01.srt"))
    dialog.subtitles.add_paths([folder / "Show.S01E01.en.srt"])
    assert dialog._ok.isEnabled()

    dialog.engine.set_engine(EngineId.AUTOSUBSYNC)
    assert not dialog._ok.isEnabled()
    assert "no fallback engine can either" in dialog.hint.text()


def test_add_job_warns_but_allows_a_fallback(
    qtbot, media_tree: Callable[..., Path], window: MainWindow
) -> None:
    folder = media_tree(["Show.S01E01.srt", "Show.S01E01.en.srt"])
    options = _subtitle_reference_options(window, EngineId.ALASS)
    dialog = AddJobDialog(options, parent=window)
    qtbot.addWidget(dialog)
    dialog.reference.set_text(str(folder / "Show.S01E01.srt"))
    dialog.subtitles.add_paths([folder / "Show.S01E01.en.srt"])
    dialog.engine.set_engine(EngineId.AUTOSUBSYNC)
    assert dialog._ok.isEnabled()
    assert "alass will run instead" in dialog.hint.text()


def test_match_summary_flags_pairings_the_engine_cannot_run(
    qtbot, media_tree: Callable[..., Path], window: MainWindow
) -> None:
    folder = media_tree(["Show.S01E01.srt", "Show.S01E01.en.srt"])
    dialog = BatchMatchDialog(_subtitle_reference_options(window), parent=window)
    qtbot.addWidget(dialog)
    dialog.load_files([folder / "Show.S01E01.srt"], [folder / "Show.S01E01.en.srt"])
    assert len(dialog.jobs()) == 1

    dialog.engine.set_engine(EngineId.AUTOSUBSYNC)
    assert dialog.jobs() == []
    assert "1 skipped" in dialog.summary.text()
    assert not dialog._ok_button.isEnabled()

    with_fallback = BatchMatchDialog(
        _subtitle_reference_options(window, EngineId.ALASS), parent=window
    )
    qtbot.addWidget(with_fallback)
    with_fallback.load_files(
        [folder / "Show.S01E01.srt"], [folder / "Show.S01E01.en.srt"]
    )
    with_fallback.engine.set_engine(EngineId.AUTOSUBSYNC)
    assert len(with_fallback.jobs()) == 1
    assert "1 will use a fallback" in with_fallback.summary.text()


def test_track_column_names_what_the_job_aligns_against(
    window: MainWindow, make_job: Callable[..., SyncJob]
) -> None:
    job = make_job("Show.S01E01")
    job.reference_track = ReferenceTrack(ReferenceKind.PGS, 2, "eng")
    window.queue.add([job])
    model = window.model
    assert model.data(model.index(0, COLUMN_TRACK)) == "PGS · eng"
    tip = str(model.data(model.index(0, COLUMN_TRACK), Qt.ItemDataRole.ToolTipRole))
    assert "s:2" in tip
    assert "automatically" in tip

    # alass cannot read PGS, so the column says what it will really use.
    job.options.engine = EngineId.ALASS
    assert model.data(model.index(0, COLUMN_TRACK)) == "Audio"


def test_sync_against_menu_overrides_the_track(
    window: MainWindow,
    make_job: Callable[..., SyncJob],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracks = [
        Track(index=0, codec="hdmv_pgs_subtitle", language="eng", title="Signs"),
        Track(index=1, codec="hdmv_pgs_subtitle", language="eng"),
    ]
    monkeypatch.setattr(window.queue, "cached_tracks", lambda *_: tracks)
    job = make_job("Show.S01E01")
    job.status = JobStatus.FAILED
    window.queue.add([job])
    window.table.selectRow(0)

    parent = QMenu()
    menu = window._reference_menu(parent)
    labels = [action.text() for action in menu.actions() if action.text()]
    assert labels[:2] == ["Automatic", "Audio"]
    assert any(label.startswith("s:1") for label in labels)

    pick = next(a for a in menu.actions() if a.text().startswith("s:1"))
    pick.trigger()
    assert job.reference_track == ReferenceTrack(
        ReferenceKind.PGS, 1, "eng", "", chosen=True
    )
    # Choosing a new reference for a failed job is a request to run it again.
    assert job.status is JobStatus.QUEUED
    assert window.model.data(window.model.index(0, COLUMN_TRACK)) == "PGS · eng"


def test_sync_against_is_disabled_for_finished_work(
    window: MainWindow, make_job: Callable[..., SyncJob]
) -> None:
    job = make_job("Show.S01E01")
    job.status = JobStatus.SUCCEEDED
    window.queue.add([job])
    window.table.selectRow(0)
    parent = QMenu()
    assert not window._reference_menu(parent).isEnabled()


def test_a_failed_alignment_points_at_the_track_menu(
    window: MainWindow, make_job: Callable[..., SyncJob]
) -> None:
    job = make_job("Show.S01E01")
    job.status = JobStatus.FAILED
    job.result = SyncResult(status=JobStatus.FAILED, error="could not align")
    window.queue.add([job])
    model = window.model
    tip = str(model.data(model.index(0, COLUMN_RESULT), Qt.ItemDataRole.ToolTipRole))
    assert "Sync against" in tip

    # lapse picks its own track, so there is nothing to point at.
    job.options.engine = EngineId.LAPSE
    tip = str(model.data(model.index(0, COLUMN_RESULT), Qt.ItemDataRole.ToolTipRole))
    assert "Sync against" not in tip


def test_sync_against_picks_by_language_across_videos(
    window: MainWindow,
    make_job: Callable[..., SyncJob],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pgs = "hdmv_pgs_subtitle"
    one, two = make_job("Show.S01E01"), make_job("Show.S01E02")
    tracks = {
        one.reference_path: [
            Track(index=0, codec=pgs, language="eng", title="Signs"),
            Track(index=1, codec=pgs, language="eng"),
        ],
        two.reference_path: [Track(index=3, codec=pgs, language="eng")],
    }
    monkeypatch.setattr(window.queue, "cached_tracks", lambda video: tracks[video])
    for job in (one, two):
        job.status = JobStatus.FAILED
    window.queue.add([one, two])
    window.table.selectAll()

    parent = QMenu()
    menu = window._reference_menu(parent)
    pick = next(a for a in menu.actions() if a.text().startswith("PGS · eng"))
    pick.trigger()
    assert one.reference_track is not None and two.reference_track is not None
    assert (one.reference_track.index, two.reference_track.index) == (1, 3)
    assert one.status is JobStatus.QUEUED


def test_sync_against_reads_unknown_tracks_off_the_gui_thread(
    window: MainWindow,
    make_job: Callable[..., SyncJob],
    monkeypatch: pytest.MonkeyPatch,
    qtbot,
) -> None:
    """ffprobe per video on the GUI thread froze the window on a right-click."""
    tracks = [Track(index=1, codec="hdmv_pgs_subtitle", language="eng")]
    probed_on: list[threading.Thread] = []

    def tracks_for(video: Path, ffmpeg_path: str = "") -> list[Track]:
        probed_on.append(threading.current_thread())
        return tracks

    monkeypatch.setattr(window.queue, "cached_tracks", lambda video: None)
    monkeypatch.setattr(window.queue, "tracks_for", tracks_for)
    job = make_job("Show.S01E01")
    job.status = JobStatus.FAILED
    window.queue.add([job])
    window.table.selectRow(0)

    parent = QMenu()
    with qtbot.waitSignal(window._tracks_read, timeout=3000):
        menu = window._reference_menu(parent)
        assert "Reading tracks..." in [action.text() for action in menu.actions()]
    labels = [action.text() for action in menu.actions()]
    assert any(label.startswith("s:1") for label in labels)
    assert "Reading tracks..." not in labels
    assert probed_on and threading.main_thread() not in probed_on


def test_batch_review_requires_an_override_for_missing_full_tracks(
    window: MainWindow,
    make_job: Callable[..., SyncJob],
    monkeypatch: pytest.MonkeyPatch,
    qtbot,
) -> None:
    first, second, third = [make_job(f"Show.S01E0{index}") for index in range(1, 4)]
    codec = "hdmv_pgs_subtitle"
    tracks = {
        first.reference_path: [Track(3, codec, "eng", "Full dialogue", default=True)],
        second.reference_path: [Track(1, codec, "en", "Full dialogue")],
        third.reference_path: [Track(2, codec, "eng", "Signs", forced=True)],
    }
    monkeypatch.setattr(window.queue, "tracks_for", lambda path, _: tracks[path])

    def review(dialog: ReferenceDialog) -> int:
        qtbot.waitUntil(dialog.batch.isEnabled)
        choice = dialog.batch.findText(
            "PGS · eng · 2 of 3 videos", Qt.MatchFlag.MatchExactly
        )
        assert choice >= 0
        dialog.batch.setCurrentIndex(choice)
        assert not dialog.apply_button.isEnabled()
        first_preview = dialog.table.item(0, 1)
        missing_preview = dialog.table.item(2, 1)
        assert first_preview is not None and "default" in first_preview.text()
        assert (
            missing_preview is not None
            and "no usable full track" in missing_preview.text()
        )
        override = dialog.table.cellWidget(2, 2)
        assert isinstance(override, QComboBox)
        assert "forced" in override.itemText(override.count() - 1)
        override.setCurrentIndex(override.count() - 1)
        assert dialog.apply_button.isEnabled()
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(ReferenceDialog, "exec", review)
    dialog = window._build_match_dialog()
    qtbot.addWidget(dialog)
    source = [first, second, third]
    dialog.load_files(
        [job.reference_path for job in source], [job.subtitle_path for job in source]
    )
    dialog._review_references()
    applied = dialog.table.item(0, MATCH_TRACK)
    assert applied is not None and "s:3" in applied.text()
    assert [job.reference_track for job in dialog.jobs()] == [
        ReferenceTrack(ReferenceKind.PGS, 3, "eng", "Full dialogue", chosen=True),
        ReferenceTrack(ReferenceKind.PGS, 1, "en", "Full dialogue", chosen=True),
        ReferenceTrack(ReferenceKind.PGS, 2, "eng", "Signs", chosen=True),
    ]


def test_reference_review_explains_audio_and_duplicate_tracks(
    window: MainWindow, make_job: Callable[..., SyncJob], qtbot
) -> None:
    duplicate, disabled, wrong_language, unreadable = [
        make_job(f"Show.S01E0{index}") for index in range(1, 5)
    ]
    jobs = [duplicate, disabled, wrong_language, unreadable]
    for job in jobs:
        job.language = "en"
    disabled.options.extract_embedded = False
    tracks = {
        duplicate.reference_path: [
            Track(0, "ass", "eng", "Full", default=True),
            Track(1, "ass", "eng", "Alternate translation"),
        ],
        disabled.reference_path: [Track(0, "ass", "eng")],
        wrong_language.reference_path: [Track(0, "ass", "jpn")],
        unreadable.reference_path: None,
    }
    dialog = ReferenceDialog(jobs, lambda path, _: tracks[path], window)
    qtbot.addWidget(dialog)
    qtbot.waitUntil(dialog.batch.isEnabled)
    assert "s:0" in dialog.preview[duplicate.id]
    assert "default track" in dialog.preview[duplicate.id]
    assert dialog.preview[disabled.id] == "Audio · embedded text is off"
    assert dialog.preview[wrong_language.id] == "Audio · no usable full track for en"
    assert "could not read tracks" in dialog.preview[unreadable.id]
    override = dialog.table.cellWidget(0, 2)
    assert isinstance(override, QComboBox)
    override.setCurrentIndex(override.count() - 1)
    assert "s:1" in dialog.preview[duplicate.id]
    assert "other full" not in dialog.preview[duplicate.id]


def test_queue_all_skips_episode_conflicts(
    window: MainWindow, tmp_path: Path, qtbot
) -> None:
    dialog = window._build_match_dialog()
    qtbot.addWidget(dialog)
    dialog.load_files(
        [tmp_path / "The Long Show S01E01.mkv"],
        [tmp_path / "The Long Show S01E02 [eng].srt"],
    )
    assert dialog.table.rowCount() == 1
    assert "1 episode or date conflicts" in dialog.summary.text()
    assert not dialog.jobs()
    dialog._set_include_all(True)
    assert not dialog.jobs()
    item = dialog.table.item(0, 0)
    assert item is not None
    item.setCheckState(Qt.CheckState.Checked)
    assert len(dialog.jobs()) == 1


def test_completed_rerun_allocates_a_new_output(
    window: MainWindow,
    make_job: Callable[..., SyncJob],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    completed = make_job("Show.S01E01")
    completed.status = JobStatus.SUCCEEDED
    completed.options.files.overwrite_input = True
    original = completed.subtitle_path.read_bytes()
    collision = completed.subtitle_path.with_suffix(".resync.srt")
    collision.write_text("existing")
    window.queue.add([completed])
    pick = ReferenceTrack(ReferenceKind.PGS, 4, "eng", chosen=True)

    def choose(jobs: list[SyncJob], *, rerun: bool) -> dict[str, ReferenceTrack]:
        assert rerun
        assert jobs[0].subtitle_path == completed.subtitle_path
        assert jobs[0].output_path.name.endswith(".resync-2.srt")
        return {jobs[0].id: pick}

    monkeypatch.setattr(window, "_choose_references", choose)
    window._rerun_with_reference([completed])
    done, rerun = window.queue.snapshot()
    assert done.status is JobStatus.SUCCEEDED
    assert rerun.id != completed.id
    assert rerun.reference_track == pick
    assert not rerun.options.files.overwrite_input
    assert not rerun.options.files.replace_output
    assert completed.subtitle_path.read_bytes() == original
    assert collision.read_text() == "existing"


def test_history_can_open_synced_output_as_a_new_reference(
    window: MainWindow,
    make_job: Callable[..., SyncJob],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    completed = make_job("Show.S01E01")
    completed.output_path.write_text("synced")
    window.store.record(completed, SyncResult(status=JobStatus.SUCCEEDED))

    def use_output(history: HistoryDialog) -> int:
        history.table.selectRow(0)
        assert history._rerun.isEnabled()
        assert history._use_subtitle.isEnabled()
        history._use_subtitle.click()
        return history.result()

    monkeypatch.setattr(HistoryDialog, "exec", use_output)
    opened: list[AddJobDialog] = []
    monkeypatch.setattr(window, "_run_add_job_dialog", opened.append)
    window._show_history()
    assert opened[0].reference.text() == str(completed.output_path)
