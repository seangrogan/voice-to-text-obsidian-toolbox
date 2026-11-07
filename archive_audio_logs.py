#!/usr/bin/env python3
"""Archive old audio logs from the Obsidian vault to a NAS (or any other) folder.

Audio files whose filename timestamp (yyMMdd_HHmmss) is more than --days old
are copied to the archive folder, verified, and only then deleted from the
vault. The transcript note that claims the audio (via `audio-source`, or a
legacy note named <audio stem>.md) is updated:

  * the `![[audio.m4a]]` embed becomes a regular link to the archived file
  * an `audio-archive` frontmatter property records where the audio went
    (`audio-source` is left alone)

Safety rules:
  * If the NAS can't be reached (or isn't writable) nothing is touched and
    the script exits 0 with a warning, so a scheduled run just tries again
    next time.
  * The source audio is deleted only after the copy is verified AND the note
    has been updated. Any failure leaves the original in place.
  * Audio with no matching transcript note is skipped (it may not have been
    transcribed yet), so it can't be archived out from under the converter.
  * Re-running is safe: an identical file already on the NAS is reused and the
    note update is idempotent.

Folders and options come from the command line or, if omitted, from
default_params.json ("audio_dir", "notes_dir", "archive_dir", "archive_days",
"nas_timeout", "no_checksum").

On Windows, use a UNC path (\\\\server\\share\\...) for the archive folder, not a
mapped drive letter: Task Scheduler usually can't see mapped drives.

Examples:
    python archive_audio_logs.py --dry-run
    python archive_audio_logs.py --archive-dir "//nas/share/audio-archive" --days 45
"""

import argparse
import hashlib
import json
import logging
import logging.handlers
import os
import re
import shutil
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import frontmatter

import vtt_config

log = logging.getLogger("archive_audio_logs")

DEFAULT_LOG = Path(__file__).resolve().parent / "logs" / "archive_audio_logs.log"

AUDIO_EXTS = {".m4a", ".mp3", ".wav", ".ogg", ".opus", ".flac", ".aac", ".wma",
              ".mp4", ".amr", ".3gp"}

_RECORDED_RE = re.compile(r"(?<!\d)(\d{6})_(\d{6})(?!\d)")  # yyMMdd_HHmmss
_FM_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)


# --------------------------------------------------------------------------- #
# Logging / helpers
# --------------------------------------------------------------------------- #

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


def recorded_at(src: Path) -> datetime | None:
    """Parse a yyMMdd_HHmmss timestamp from the filename, or None if absent/invalid."""
    m = _RECORDED_RE.search(src.stem)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1) + m.group(2), "%y%m%d%H%M%S")
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# NAS availability
# --------------------------------------------------------------------------- #

def _call_with_timeout(fn, timeout: float):
    """Run fn() in a daemon thread; a dead SMB share can block for minutes."""
    box: dict = {}

    def target():
        try:
            box["value"] = fn()
        except BaseException as e:  # noqa: BLE001 - re-raised below
            box["error"] = e

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise TimeoutError(f"no response after {timeout:.0f}s")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def nas_ready(archive: Path, timeout: float) -> bool:
    """True if the archive folder is reachable and writable.

    Only the final folder is created (never its parents), so a missing share or
    drive can't cause a stray local folder to appear.
    """
    def probe() -> None:
        if not archive.is_dir():
            if not archive.parent.is_dir():
                raise FileNotFoundError(f"{archive.parent} is not reachable")
            archive.mkdir()
        test = archive / f".write_test_{os.getpid()}"
        test.write_text("ok", encoding="utf-8")
        test.unlink()

    try:
        _call_with_timeout(probe, timeout)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("NAS archive folder not available (%s: %s)", type(e).__name__, e)
        return False


# --------------------------------------------------------------------------- #
# Finding work
# --------------------------------------------------------------------------- #

def find_candidates(audio_dir: Path, cutoff: datetime) -> list[Path]:
    """Audio files in the vault whose filename timestamp is before the cutoff."""
    out = []
    for p in sorted(audio_dir.iterdir()):
        if not p.is_file() or p.name.startswith(".") or p.suffix.lower() not in AUDIO_EXTS:
            continue
        rec = recorded_at(p)
        if rec is None:
            log.info("No timestamp in filename, leaving alone: %s", p.name)
            continue
        if rec < cutoff:
            out.append(p)
    return out


def scan_notes(notes_dir: Path) -> tuple[dict[str, Path], dict[str, Path]]:
    """Return (by_source, legacy): audio filename -> note, and note stem -> note."""
    by_source: dict[str, Path] = {}
    legacy: dict[str, Path] = {}
    for note in sorted(notes_dir.rglob("*.md")):
        try:
            meta = frontmatter.load(str(note), encoding="utf-8").metadata
        except Exception as e:  # noqa: BLE001
            log.warning("Could not read frontmatter of %s (%s)", note.name, e)
            meta = {}
        source = meta.get("audio-source")
        if source:
            if source in by_source:
                log.warning("Multiple notes claim audio-source '%s': %s and %s -- using the first",
                            source, by_source[source].name, note.name)
                continue
            by_source[source] = note
        else:
            legacy.setdefault(note.stem, note)
    return by_source, legacy


# --------------------------------------------------------------------------- #
# Copy + verify
# --------------------------------------------------------------------------- #

def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def identical(a: Path, b: Path, checksum: bool) -> bool:
    if a.stat().st_size != b.stat().st_size:
        return False
    return not checksum or sha256(a) == sha256(b)


def unique_dest(dst_dir: Path, name: str) -> Path:
    """Non-existing path in dst_dir, appending _0001, _0002, ... on collision."""
    candidate = dst_dir / name
    if not candidate.exists():
        return candidate
    stem, suffix = Path(name).stem, Path(name).suffix
    counter = 1
    while True:
        candidate = dst_dir / f"{stem}_{counter:04d}{suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


def copy_to_archive(src: Path, archive: Path, checksum: bool) -> Path:
    """Copy src into archive and verify it. Returns the final archived path.

    Copies to <name>.part first, verifies, then renames, so a half-written file
    never looks like a finished one.
    """
    dest = archive / src.name
    if dest.exists():
        if identical(src, dest, checksum):
            log.info("    already on NAS, reusing: %s", dest.name)
            return dest
        dest = unique_dest(archive, src.name)  # same name, different audio

    tmp = dest.with_name(dest.name + ".part")
    try:
        shutil.copy2(src, tmp)
        if not identical(src, tmp, checksum):
            raise OSError("verification failed: copy differs from source")
        tmp.replace(dest)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return dest


# --------------------------------------------------------------------------- #
# Note update (text-level, so frontmatter formatting/dates are left untouched)
# --------------------------------------------------------------------------- #

def update_note(note: Path, audio_name: str, archived: Path) -> None:
    """Point the note at the archived audio. Safe to run more than once."""
    text = note.read_bytes().decode("utf-8")
    eol = "\r\n" if "\r\n" in text else "\n"
    uri = archived.absolute().as_uri()
    link = f"[{audio_name}]({uri})"

    head, body = "", text
    m = _FM_RE.match(text)
    if m:
        block = m.group(1)
        prop = f"audio-archive: {json.dumps(uri)}"
        if re.search(r"^audio-archive:", block, re.M):
            block = re.sub(r"^audio-archive:[^\r\n]*", lambda _: prop, block,
                           count=1, flags=re.M)
        elif re.search(r"^audio-source:", block, re.M):
            block = re.sub(r"^(audio-source:[^\r\n]*)", lambda mm: mm.group(1) + eol + prop,
                           block, count=1, flags=re.M)
        else:
            block += eol + prop
        head = text[:m.start(1)] + block + text[m.end(1):m.end()]
        body = text[m.end():]

    # Matches the original embed ![[name]] and a previously written archive link.
    pat = re.compile(
        r"!?\[\[" + re.escape(audio_name) + r"(?:\|[^\]]*)?\]\]"
        r"|\[" + re.escape(audio_name) + r"\]\(file:[^)\s]*\)")
    new_body, n = pat.subn(lambda _: link, body)
    if n == 0:  # note had no embed; add the link at the end
        new_body = body.rstrip("\r\n") + eol + eol + link + eol

    tmp = note.with_name(note.name + ".tmp")
    try:
        tmp.write_bytes((head + new_body).encode("utf-8"))
        tmp.replace(note)
    finally:
        tmp.unlink(missing_ok=True)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--audio-dir", type=Path, default=None,
                    help="vault folder holding the audio (default: %(default)s)")
    ap.add_argument("--notes-dir", type=Path, default=None,
                    help="vault folder holding the transcripts (default: %(default)s)")
    ap.add_argument("--archive-dir", type=Path, default=None,
                    help="NAS folder to archive into (default: %(default)s)")
    ap.add_argument("-d", "--days", dest="archive_days", type=float, default=30, metavar="DAYS",
                    help="archive audio recorded more than this many days ago (default: %(default)s)")
    ap.add_argument("--nas-timeout", type=float, default=15, metavar="SECONDS",
                    help="how long to wait for the NAS to respond (default: %(default)s)")
    ap.add_argument("--no-checksum", action="store_true",
                    help="verify copies by file size only (faster, less thorough)")
    ap.add_argument("--dry-run", action="store_true",
                    help="list what would be archived; touch nothing (NAS isn't contacted)")
    ap.add_argument("--log-file", type=Path, default=DEFAULT_LOG,
                    help="log file path (default: %(default)s)")
    keys = ("audio_dir", "notes_dir", "archive_dir", "archive_days", "nas_timeout", "no_checksum")
    args = vtt_config.parse_args(ap, {k: k for k in keys})
    vtt_config.require(ap, args, [("audio_dir", "--audio-dir", "audio_dir"),
                                  ("notes_dir", "--notes-dir", "notes_dir"),
                                  ("archive_dir", "--archive-dir", "archive_dir")])
    return args


def run(args: argparse.Namespace) -> int:
    if not args.audio_dir.is_dir():
        log.error("Audio folder not found: %s", args.audio_dir)
        return 1
    if not args.notes_dir.is_dir():
        log.error("Notes folder not found: %s", args.notes_dir)
        return 1

    cutoff = datetime.now() - timedelta(days=args.archive_days)
    candidates = find_candidates(args.audio_dir, cutoff)
    log.info("%d audio file(s) recorded before %s", len(candidates), cutoff.strftime("%Y-%m-%d %H:%M"))
    if not candidates:
        return 0

    by_source, legacy = scan_notes(args.notes_dir)
    todo: list[tuple[Path, Path]] = []
    for src in candidates:
        note = by_source.get(src.name) or legacy.get(src.stem)
        if note is None:
            log.warning("No transcript note for %s; skipping (not transcribed yet?)", src.name)
            continue
        todo.append((src, note))

    if args.dry_run:
        for src, note in todo:
            log.info("  would archive: %s (note: %s)", src.name, note.name)
        return 0
    if not todo:
        return 0

    if not nas_ready(args.archive_dir, args.nas_timeout):
        log.warning("Skipping archiving this run; will retry next time. Nothing was changed.")
        return 0

    checksum = not args.no_checksum
    ok = failed = 0
    for src, note in todo:
        log.info("  %s -> %s", src.name, args.archive_dir)
        t0 = time.monotonic()
        try:
            archived = copy_to_archive(src, args.archive_dir, checksum)
        except OSError as e:
            failed += 1
            log.error("    copy failed: %s", e)
            if not nas_ready(args.archive_dir, args.nas_timeout):
                log.warning("NAS connection lost; stopping. Originals are untouched.")
                break
            continue

        try:
            update_note(note, src.name, archived)
        except Exception as e:  # noqa: BLE001
            failed += 1
            log.error("    could not update note %s (%s); keeping original audio", note.name, e)
            continue

        try:
            src.unlink()
        except OSError as e:
            failed += 1
            log.error("    archived and note updated, but could not delete %s: %s", src.name, e)
            continue

        ok += 1
        log.info("    archived in %.1fs", time.monotonic() - t0)

    log.info("Done: %d archived, %d failed", ok, failed)
    return 1 if failed else 0


def archive_audio_logs() -> int:
    args = parse_args()
    setup_logging(args.log_file)

    start = time.monotonic()
    log.info("=== Run started: audio=%s notes=%s archive=%s days=%s dry_run=%s ===",
             args.audio_dir, args.notes_dir, args.archive_dir, args.archive_days, args.dry_run)
    try:
        rc = run(args)
    except Exception:
        log.exception("Unhandled error")
        rc = 2
    log.info("=== Run finished: exit code %d, %.1fs ===", rc, time.monotonic() - start)
    return rc


if __name__ == "__main__":
    sys.exit(archive_audio_logs())
