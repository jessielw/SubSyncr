"""Exercise the shipped executable using only the build host's Python stdlib.

The control pipe stays open until the worker finishes: EOF means cancellation.
This also works with the windowed Windows executable, whose ordinary CLI has
no terminal streams. The default test needs no ffmpeg. Pass its folder to also
test extraction from a generated MKV.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import queue
import subprocess
import tempfile
import threading
import time


def timestamp(seconds: float) -> str:
    milliseconds = round(seconds * 1000)
    return (
        f"{milliseconds // 3600000:02}:{milliseconds // 60000 % 60:02}:"
        f"{milliseconds // 1000 % 60:02},{milliseconds % 1000:03}"
    )


def subtitles(path: Path, shift: float) -> None:
    position = 4.0
    blocks = []
    for index, step in enumerate((3.1, 5.7, 2.3, 8.2, 4.4, 6.9, 3.5) * 6, 1):
        blocks.append(
            f"{index}\n{timestamp(position + shift)} --> "
            f"{timestamp(position + shift + 1.4)}\nExample {index}\n"
        )
        position += step
    path.write_text("\n".join(blocks), encoding="utf-8")


def media_reference(root: Path, ffmpeg: Path) -> Path:
    """Generate a short blank video with two distinguishable subtitle tracks."""
    alternate = root / "alternate.srt"
    subtitles(alternate, 1.0)
    video = root / "reference.mkv"
    subprocess.run(
        [
            str(ffmpeg),
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            "color=size=64x64:rate=1:duration=4",
            "-i",
            str(root / "reference.srt"),
            "-i",
            str(alternate),
            "-map",
            "0:v",
            "-map",
            "1:s",
            "-map",
            "2:s",
            "-c:v",
            "ffv1",
            "-c:s",
            "srt",
            "-metadata:s:s:0",
            "language=eng",
            "-metadata:s:s:1",
            "language=spa",
            str(video),
        ],
        check=True,
        timeout=30,
    )
    return video


def smoke_test(
    executable: Path, timeout: float = 60, *, ffmpeg_dir: Path | None = None
) -> None:
    executable = executable.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="subsyncr-smoke-") as scratch:
        root = Path(scratch)
        reference = root / "reference.srt"
        subtitles(reference, 0)
        items = []
        for language in ("en", "es"):
            source = root / f"input.{language}.srt"
            subtitles(source, 6.5)
            items.append(
                {
                    "id": language,
                    "subtitle": str(source),
                    "output": str(root / f"output.{language}.srt"),
                }
            )
        spec = {
            "engine": "ffsubsync",
            "reference": str(reference),
            "items": items,
            "options": {
                "files": {"encoding": "utf-8", "output_encoding": "utf-8"},
                "ffsubsync": {"no_fix_framerate": True, "pgs_ref_stream": ""},
            },
        }
        expected = -6.5
        if ffmpeg_dir is not None:
            ffmpeg_dir = ffmpeg_dir.resolve(strict=True)
            ffmpeg = ffmpeg_dir / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
            spec["reference"] = str(media_reference(root, ffmpeg))
            options = spec["options"]
            assert isinstance(options, dict)
            options["environment"] = {"ffmpeg_path": str(ffmpeg_dir)}
            spec["reference_track"] = {
                "kind": "text",
                "index": 1,
                "language": "spa",
                "chosen": True,
            }
            expected = -5.5
        env = dict(os.environ, SUBSYNCR_DATA_DIR=str(root / "data"))
        # Prove a subtitle reference works without discovering a host ffmpeg.
        env["PATH"] = str(root)
        with (root / "stderr.txt").open("w+", encoding="utf-8") as stderr:
            process = subprocess.Popen(
                [str(executable), "--sync-worker"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
                text=True,
                encoding="utf-8",
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            events: queue.Queue[str | None] = queue.Queue()

            def read() -> None:
                assert process.stdout is not None
                for line in process.stdout:
                    events.put(line)
                events.put(None)

            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            try:
                assert process.stdin is not None
                process.stdin.write(json.dumps(spec) + "\n")
                process.stdin.flush()
                deadline = time.monotonic() + timeout
                results = {}
                while len(results) < len(items):
                    line = events.get(timeout=max(0.01, deadline - time.monotonic()))
                    if line is None:
                        break
                    event = json.loads(line)
                    if event.get("event") == "result":
                        results[event["job_id"]] = event
                if len(results) != len(items):
                    raise RuntimeError(f"Worker did not report every result: {results}")
                for item in items:
                    result = results[item["id"]]
                    if result.get("status") != "succeeded":
                        raise RuntimeError(f"Frozen sync failed: {result}")
                    offset = result.get("offset_seconds")
                    if offset is None or abs(float(offset) - expected) > 0.25:
                        raise RuntimeError(f"Wrong alignment offset: {result}")
                    output = Path(item["output"]).read_text(encoding="utf-8")
                    start = timestamp(4.0 if ffmpeg_dir is None else 5.0)[:9]
                    if start not in output or "Example 42" not in output:
                        raise RuntimeError(
                            "Output cues are missing or incorrectly shifted"
                        )
                process.stdin.close()
                if process.wait(timeout=10) != 0:
                    raise RuntimeError("Frozen worker returned an error exit code")
            except Exception:
                process.kill()
                process.wait(timeout=10)
                stderr.seek(0)
                print(stderr.read())
                raise
            finally:
                if process.stdin is not None:
                    process.stdin.close()
                reader.join(timeout=2)
                if process.stdout is not None:
                    process.stdout.close()
    source = "subtitle file" if ffmpeg_dir is None else "chosen MKV subtitle track"
    print(
        f"Frozen sync passed: {executable.name} "
        f"(2 subtitles, {expected:+.1f}s, {source})"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("--ffmpeg-dir", type=Path)
    args = parser.parse_args()
    smoke_test(args.executable, ffmpeg_dir=args.ffmpeg_dir)
