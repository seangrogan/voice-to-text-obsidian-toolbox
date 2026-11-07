#!/usr/bin/env python3
"""Run the audio pipeline: move audio logs, transcribe them, archive old audio.

Step 1: move_audio_logs.py          (recorder/sync folder -> audio folder)
Step 2: voice_to_text_converter.py  (audio folder -> Markdown notes folder)
Step 3: archive_audio_logs.py       (old audio -> archive folder, e.g. a NAS)
        Optional: runs only when an archive folder is configured.

Each step runs even if an earlier one fails, so files already sitting in the
audio folder still get transcribed. The exit code is non-zero if any step failed.

Defaults come from default_params.json next to the scripts (copy
default_params.example.json to get started); command-line arguments override it:
    src          folder new recordings land in (e.g. a Nextcloud folder)
    audio_dir    folder audio is moved into and transcribed from
    notes_dir    folder the Markdown transcripts are written to
    archive_dir  (optional) folder old audio is archived to; null = skip archiving

The same config file is passed on to each step, so step-specific settings in it
(e.g. "ext", "nas_timeout", "no_checksum") apply too.

Examples:
    python obsidian_vtt.py                                    # everything from default_params.json
    python obsidian_vtt.py --model small --time-limit 90      # override a few values
    python obsidian_vtt.py --config work_params.json          # use a different config file
"""

import argparse
import logging
import logging.handlers
import subprocess
import sys
import time
from pathlib import Path

import vtt_config

log =logging.getLogger("run_audio_pipeline")

SCRIPT_DIR = Path(__file__).resolve().parent
MOVE_SCRIPT = SCRIPT_DIR / "move_audio_logs.py"
CONVERT_SCRIPT = SCRIPT_DIR / "voice_to_text_converter.py"
ARCHIVE_SCRIPT = SCRIPT_DIR / "archive_audio_logs.py"

DEFAULT_LOG = SCRIPT_DIR / "logs" / "run_audio_pipeline.log"


def setup_logging(log_file: Path) -> None:
    """Log to a rotating file, and to the console when one is attached."""
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)

    log_file.parent.mkdir(parents=True, exist_ok=True)
    fh = logging.handlers.RotatingFileHandler(
        log_file, maxBytes=1_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)

    if sys.stderr is not None:  # None under pythonw.exe
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root.addHandler(sh)


def run_step(name: str, cmd: list[str]) -> int:
    """Run one script with the same Python interpreter; return its exit code."""
    log.info("--- %s: starting ---", name)
    log.info("Command: %s", subprocess.list2cmdline(cmd))
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=SCRIPT_DIR,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        rc = proc.returncode
    except Exception:
        log.exception("%s: could not be launched", name)
        return 2

    if rc != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-20:]
        for line in tail:
            log.error("  [%s] %s", name, line)
    log.info("--- %s: finished, exit code %d, %.1fs (details in its own log) ---",
             name, rc, time.monotonic() - t0)
    return rc


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--src", type=Path, default=None,
                    help="folder to move audio from (default: %(default)s)")
    ap.add_argument("--audio-dir", type=Path, default=None,
                    help="folder the audio is moved into and transcribed from (default: %(default)s)")
    ap.add_argument("--notes-dir", type=Path, default=None,
                    help="folder for Markdown transcripts (default: %(default)s)")
    ap.add_argument("--settle", type=float, default=None,
                    help="seconds a file must stay unchanged before moving (default: %(default)s)")
    ap.add_argument("-m", "--model", default=None,
                    help="Whisper model (default: %(default)s)")
    ap.add_argument("-l", "--language", default=None,
                    help="language code, e.g. 'en' (default: %(default)s)")
    ap.add_argument("-t", "--time-limit", type=float, default=None, metavar="MINUTES",
                    help="converter time limit in minutes (default: %(default)s)")
    ap.add_argument("--archive-dir", type=Path, default=None,
                    help="folder to archive old audio into, e.g. a NAS share; "
                         "archiving is skipped if unset (default: %(default)s)")
    ap.add_argument("--archive-days", type=float, default=None, metavar="DAYS",
                    help="archive audio recorded more than this many days ago (default: %(default)s)")
    ap.add_argument("--log-file", type=Path, default=DEFAULT_LOG,
                    help="log file path (default: %(default)s)")
    keys = ("src", "audio_dir", "notes_dir", "archive_dir", "settle",
            "model", "language", "time_limit", "archive_days")
    args = vtt_config.parse_args(ap, {k: k for k in keys})
    vtt_config.require(ap, args, [("src", "--src", "src"),
                                  ("audio_dir", "--audio-dir", "audio_dir"),
                                  ("notes_dir", "--notes-dir", "notes_dir")])
    return args


def run(args: argparse.Namespace) -> int:
    py = sys.executable
    # Hand the same config file to every step so its step-specific keys apply.
    cfg = ["--config", str(args.config)] if args.config.is_file() else []

    move_cmd = [py, str(MOVE_SCRIPT), str(args.src), str(args.audio_dir), *cfg]
    if args.settle is not None:
        move_cmd += ["--settle", str(args.settle)]

    convert_cmd = [py, str(CONVERT_SCRIPT), str(args.audio_dir), str(args.notes_dir), *cfg]
    if args.model:
        convert_cmd += ["--model", args.model]
    if args.language:
        convert_cmd += ["--language", args.language]
    if args.time_limit is not None:
        convert_cmd += ["--time-limit", str(args.time_limit)]

    move_rc = run_step("move_audio_logs", move_cmd)
    if move_rc != 0:
        log.warning("Move step failed; running the conversion anyway.")
    convert_rc = run_step("voice_to_text_converter", convert_cmd)

    archive_rc = 0
    if args.archive_dir is None:
        log.info("No archive folder configured; skipping the archive step.")
    else:
        archive_cmd = [py, str(ARCHIVE_SCRIPT),
                       "--audio-dir", str(args.audio_dir),
                       "--notes-dir", str(args.notes_dir),
                       "--archive-dir", str(args.archive_dir), *cfg]
        if args.archive_days is not None:
            archive_cmd += ["--days", str(args.archive_days)]
        archive_rc = run_step("archive_audio_logs", archive_cmd)

    return 0 if move_rc == 0 and convert_rc == 0 and archive_rc == 0 else 1


def main() -> int:
    args = parse_args()
    setup_logging(args.log_file)

    start = time.monotonic()
    log.info("=== Pipeline started (config: %s%s) ===", args.config,
             "" if args.config.is_file() else " -- not found, using command-line values only")
    try:
        rc = run(args)
    except Exception:
        log.exception("Unhandled error")
        rc = 2
    log.info("=== Pipeline finished: exit code %d, %.1fs ===", rc, time.monotonic() - start)
    return rc


if __name__ == "__main__":
    sys.exit(main())