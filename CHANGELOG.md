# Changelog

## [0.2.1] - 2027-01-01

### Added

- **Add job** accepts several subtitles for one video, from any folders, and
  queues a job for each. Files can also be dropped onto the dialog, and a
  subtitle that looks like a different episode is pointed out.
- **Match folders** pairs generically named subtitles such as
  `Subs/Show.S01E01/2_English.srt` using the folder they are in.
- **Assign unmatched** in the match review gives a video any scanned subtitles
  that matched nothing, most similar first. **Choose subtitles** accepts several
  files at once, and files can be dropped onto a video's row.
- **Add job** offers the matching subtitles it finds near the chosen video.
- Matching reads episode numbers without a season, such as `Show - 05`,
  `Show Ep 5` and `Show S2 - 05`, and flags pairs whose numbers differ.

### Changed

- Dropping several folders, or folders and files together, uses everything that
  was dropped.
- Dropping one video with any number of subtitles, or only subtitles, opens
  **Add job** with them filled in.
- One episode can take subtitles in different languages from different releases.
- The command-line `match` and batch runs use the same improved pairing, so they
  can queue subtitles that were previously left out.
- Files named only after a language, such as `English.srt`, now show that language.
- **Add job** uses the output location from Settings, as **Match folders** does.
- **Add job** blocks outputs that would collide with each other or with an input.

## [0.2.0] - 2026-12-30

### Added

- **Review reference tracks** previews each video's exact subtitle stream, title,
  language, and flags. Apply a shared text or PGS choice across a batch and resolve
  missing matches per video.
- The reference preview explains audio fallbacks, flags unreadable track metadata,
  and shows why Automatic picked one track when several full tracks share a language.
- Rerun completed jobs with another track from the queue or History. Reruns write a
  separate `.resync` file. You can also start a new job using a completed subtitle
  as its reference.
- Open a completed subtitle or its output folder directly from the Queue menu.
- **Preview timing** from the queue or History compares original and synced cue
  times near the beginning, middle, and end of a completed text subtitle.
  In-place results use the saved original backup when available.
- **Review uncertain matches** filters the batch review to close fuzzy matches
  and episode or date conflicts while preserving which pairings are checked.
- The packaged smoke test can verify that the worker extracts the selected
  subtitle track from a generated MKV.

### Changed

- New jobs wait for **Start queue**, even while another batch is running.
- The queue identifies jobs waiting for Start and estimates time for scheduled
  work. The progress column names each sync stage, and the engine column shows
  the active engine when a job falls back.
- Automatic references prefer full embedded subtitles in the input language by
  default. Matching recognizes bracketed tags such as `[eng]` and prefers the
  matching accessibility variant when both regular and SDH tracks are available.
- Suggested pairs with conflicting episode numbers or air dates stay unchecked.
  **Queue all matched** and CLI batches skip these pairs.
- Select a successful job to show **Preview timing** and **Open output folder**
  below the queue.
- **Add job** and **Match folders** warn when selected media needs missing
  FFmpeg tools and identify existing output files before queueing.
- History previews flag subtitle files with a modification time after the
  selected run finished.

### Fixed

- Explicit text-track choices work with automatic embedded text disabled, and
  fallback engines must support the source selected for the job.
- Changing scan inputs clears the previous pairings. An empty scan leaves
  nothing to queue.
- **Start queue** and **Retry** use the current FFmpeg folder for pending media
  jobs so correcting it in Settings also fixes jobs already in the queue.

## [0.1.3] - 2026-12-2

### Changed

- PGS reference timings load faster from MKVs with a complete subtitle index.
  ffsubsync reads the selected track through the file's Cues and falls back to
  `ffprobe` when it can't verify that the index covers every packet.
- **Clear sync cache** in Settings → General clears saved audio and PGS timings.
  If jobs are running, Settings asks you to wait until they finish.

## [0.1.2] - 2026-11-20

### Fixed

- The window no longer stops responding while a batch runs. Each progress tick
  made the queue table re-measure its auto-sized columns across up to 1000 rows,
  about 140 ms per tick on a long queue. The table now measures only the rows on
  screen, so a tick costs about 5 ms.
- Worker events (progress, log lines, job updates) now reach the window in
  batches, at most about ten times a second, not one repaint and status recount
  per event. A busy batch can no longer pile up a backlog the window can't get
  through. The log pane adds each batch in one go, and if a tool floods it, only
  the newest lines are kept (the log file still has every line).
- A finishing group no longer resets the queue table, so the selection and
  scroll position stay where they were.
- Cancel running no longer freezes the window. Stopping a worker can take up
  to 7 seconds (grace period, then terminate, then kill), and this ran on the
  GUI thread, one worker after another. Workers now stop in parallel in the
  background. Quitting still waits for them, with the window hidden, up to a
  single 10-second limit.
- Starting a group no longer holds up the window while it checks for clashing
  output paths. That check resolved and stat'ed every path of every other
  queued job while holding the lock the window reads the queue through. It now
  runs outside the lock and reads each path from disk once.
- Saving the queue to its database no longer holds that lock either, so the
  window doesn't wait on SQLite while workers claim or finish groups.
- The right-click Sync against menu no longer runs ffprobe on the GUI thread
  (once per selected video, slow on a network share). It uses tracks it has
  already read; for the rest it shows "Reading tracks..." and fills itself in
  once a background read finishes.
- Match folders scans the folders and matches the files on a background thread,
  so a large or networked folder no longer freezes the dialog.

## [0.1.1] - 2026-11-12

### Changed

- Skip Signs & Songs and forced-titled PGS tracks when choosing the reference
  automatically, even when the release leaves them unflagged or makes them default.
- Settle each job's reference track (audio, PGS, or extracted text) when it is
  queued rather than mid-run, so the speech cache is keyed by the track actually
  used. A retry no longer reuses timings cached from the wrong track, and arrays
  built from an extracted subtitle are no longer mixed up with audio ones.
- Show each job's reference track in a new Track column, and change it from the
  queue's right-click menu (Sync against: Automatic, Audio, or any track in the
  video). Picking a track for a failed job queues it again.
- Open file and folder dialogs in the folder last dropped on the window or browsed
  to, remembered across restarts. A field that already names a path still wins.
- Name the track a failed ffsubsync alignment used (e.g. "against PGS · eng (s:0)"),
  and point the Result tooltip at Sync against so another track is one click away.
- A video whose tracks cannot be read when it is queued (ffprobe missing, a network
  share still waking up) is no longer settled as Audio for good: the track is picked
  when the job runs, and Retry reads the video again.
- Sync against works across several videos: it offers each track language every
  selected video has in full (e.g. "PGS · eng") and gives each episode its own
  matching stream, so a whole season can be switched in one click.

## [0.1.0] - 2026-10-01

First public release of SubSyncr.

- Review folder matches by episode identifier, normalized name, or fuzzy similarity;
  queue multiple languages and forced/SDH variants against one reference.
- Synchronize with ffsubsync, alass, lapse, or autosubsync, with an optional fallback
  chain, embedded subtitle references, PGS timings, and reusable speech analysis.
- Run parallel jobs, cancel groups, retry failures, recover pending work after a
  restart, and search completed-job history.
- Write through temporary files; preserve existing output on failed or low-quality
  syncs; require a usable backup when backup-before-overwrite is enabled. Reject
  conflicting queue destinations and retain language tags in video-based names.
- Follow the system's light/dark appearance, copy support diagnostics, and access
  help and issue reporting from the Help menu.

Portable builds target Windows x64, Linux x64, and macOS arm64/x64. Audio references
require an external ffmpeg/ffprobe installation. macOS builds are ad-hoc signed,
without Developer ID signing or notarization; Windows builds are unsigned. The Windows
CLI requires a source installation; the packaged Windows executable is a GUI app.
