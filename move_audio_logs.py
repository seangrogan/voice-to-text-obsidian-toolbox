#!/usr/bin/env python3
"""Move audio logs from a sync folder (e.g. Nextcloud) to a destination folder.

Files are MOVED, not copied: they are removed from SRC once transferred.

Usage:
    python move_audio_logs.py [SRC DST] [--ext .m4a .mp3 ...] [--settle 10]

SRC and DST default to "src" and "audio_dir" in default_params.json.

If a file with the same name already exists in DST, a counter is appended
to the moved file's name: log.m4a -> log_1.m4a -> log_2.m4a ...
"""

import argparse
import logging
import logging.handlers
import shutil
import sys
import time
from pathlib import Path

import vtt_config

log =logging.getLogger("move_audio_logs")

DEFAULT_EXTS = [".m4a", ".mp3", ".wav", ".ogg", ".opus", ".aac", ".flac", ".amr", ".3gp"]

# Log next to this script (NOT the working directory, which Task Scheduler
# often sets to C:\Windows\System32).
DEFAULT_LOG = Path(__file__).resolve().parent / "logs" / "move_audio_logs.log"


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

    logging.captureWarnings(True)


def is_temp(path: Path) -> bool:
    """Skip hidden files and Nextcloud/partial-upload temp files."""
    name = path.name
    return name.startswith(".") or name.endswith((".part", ".tmp", ".filepart"))


def is_stable(path: Path, settle: float) -> bool:
    """True if the file size hasn't changed for `settle` seconds."""
    try:
        size_before = path.stat().st_size
        time.sleep(settle)
        return path.stat().st_size == size_before
    except FileNotFoundError:
        return False


def unique_dest(dst_dir: Path, name: str) -> Path:
    """Return a non-existing path in dst_dir, appending _1, _2, ... on collision."""
    candidate = dst_dir / name
    if not candidate.exists():
        return candidate
    stem, suffix = Path(name).stem, Path(name).suffix
    counter = 1
    while True:
        candidate = dst_dir / f"{stem}_{str(counter).zfill(4)}{suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Move audio logs, appending a counter on name collisions.")
    parser.add_argument("src", type=Path, nargs="?", default=None,
                        help="Source folder (default: %(default)s)")
    parser.add_argument("dst", type=Path, nargs="?", default=None,
                        help="Destination folder (default: %(default)s)")
    parser.add_argument("--ext", nargs="+", default=DEFAULT_EXTS,
                        help="File extensions to move (default: %(default)s)")
    parser.add_argument("--settle", type=float, default=10,
                        help="Seconds a file's size must stay unchanged before moving (default: %(default)s)")
    parser.add_argument("--log-file", type=Path, default=DEFAULT_LOG,
                        help="log file path (default: %(default)s)")
    args = vtt_config.parse_args(parser, {"src": "src", "audio_dir": "dst",
                                          "ext": "ext", "settle": "settle"})
    vtt_config.require(parser, args, [("src", "SRC", "src"), ("dst", "DST", "audio_dir")])
    return args


def run(args: argparse.Namespace) -> int:
    if not args.src.is_dir():
        log.error("Source is not a directory: %s", args.src)
        return 1
    args.dst.mkdir(parents=True, exist_ok=True)

    exts = {e.lower() if e.startswith(".") else f".{e.lower()}" for e in args.ext}
    moved = 0
    failed = 0

    for path in sorted(args.src.iterdir()):
        if not path.is_file() or is_temp(path) or path.suffix.lower() not in exts:
            continue
        if not is_stable(path, args.settle):
            log.info("Skipping (still changing): %s", path.name)
            continue
        target = unique_dest(args.dst, path.name)
        try:
            shutil.move(str(path), str(target))
        except OSError as e:
            failed += 1
            log.error("Failed to move %s: %s", path.name, e)
            continue
        log.info("Moved: %s -> %s", path.name, target.name)
        moved += 1

    log.info("Done. %d file(s) moved, %d failed.", moved, failed)
    return 0


def move_audio_logs() -> int:
    args = parse_args()
    setup_logging(args.log_file)

    start = time.monotonic()
    log.info("=== Run started: src=%s dst=%s settle=%ss exts=%s ===",
             args.src, args.dst, args.settle, " ".join(args.ext))
    try:
        rc = run(args)
    except Exception:
        log.exception("Unhandled error")
        rc = 2
    log.info("=== Run finished: exit code %d, %.1fs ===", rc, time.monotonic() - start)
    return rc


if __name__ == "__main__":
    sys.exit(move_audio_logs())
