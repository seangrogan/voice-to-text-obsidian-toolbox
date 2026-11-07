#!/usr/bin/env python3
"""
Transcribe audio files in folder A into Markdown notes in folder B.

Each note records the audio file it came from in an `audio-source` frontmatter
property, so notes can be renamed freely and are still matched to their audio.

A file is (re)transcribed when:
  * no note in B (searched recursively) claims it via `audio-source`, and there
    is no legacy note named <audio stem>.md, or
  * the matching note was made with a smaller Whisper model than requested
    (or has no recognizable `model-type` in its frontmatter). The note is
    rewritten in place, keeping whatever name you gave it.

Folders A and B come from the command line or, if omitted, from "audio_dir"
and "notes_dir" in default_params.json (as do --model, --language and
--time-limit).

Transcription runs locally with openai-whisper; no audio leaves your machine
(the model weights are downloaded once on first use).

Examples:
    python voice_to_text_converter.py A B                  # A and B are folders
    python voice_to_text_converter.py A B --model small
    python voice_to_text_converter.py A B --dry-run
    python voice_to_text_converter.py A B --model large --time-limit 90
"""

import argparse
import logging
import logging.handlers
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import frontmatter
import whisper

import vtt_config

log = logging.getLogger("voice_to_text_converter")

# Log next to this script (NOT the working directory, which Task Scheduler
# often sets to C:\Windows\System32).
DEFAULT_LOG = Path(__file__).resolve().parent / "logs" / "voice_to_text_converter.log"

AUDIO_EXTS = {".m4a", ".mp3", ".wav", ".ogg", ".flac", ".aac", ".wma", ".mp4"}

# Higher rank = better model. Used to decide whether an existing note is outdated.
MODEL_RANK = {"tiny": 10, "base": 20, "small": 30, "medium": 40, "turbo": 45, "large": 50}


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

    logging.captureWarnings(True)  # route library warnings (e.g. from whisper) into the log


def index_audio_by_stem(folder: Path) -> dict[str, list[Path]]:
    """Map filename-without-extension -> audio files with that stem."""
    index: dict[str, list[Path]] = {}
    for p in sorted(folder.iterdir()):
        if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in AUDIO_EXTS:
            index.setdefault(p.stem, []).append(p)
    return index


def scan_notes(b_root: Path) -> tuple[dict[str, tuple[Path, float]], dict[str, tuple[Path, float]]]:
    """
    Index the notes in B (recursively).

    Returns (by_source, legacy):
      by_source: audio filename (from `audio-source`) -> (note path, model rank)
      legacy:    note stem for notes with no `audio-source` -> (note path, model rank)
    """
    by_source: dict[str, tuple[Path, float]] = {}
    legacy: dict[str, tuple[Path, float]] = {}
    for note in sorted(b_root.rglob("*.md")):
        try:
            meta = frontmatter.load(str(note), encoding="utf-8").metadata
        except Exception as e:
            log.warning("Could not read frontmatter of %s (%s)", note.name, e)
            meta = {}
        rank = MODEL_RANK.get(meta.get("model-type"), float("-inf"))
        source = meta.get("audio-source")
        if source:
            if source in by_source:
                log.warning("Multiple notes claim audio-source '%s': %s and %s -- using the first",
                            source, by_source[source][0].name, note.name)
                continue
            by_source[source] = (note, rank)
        else:
            legacy.setdefault(note.stem, (note, rank))
    return by_source, legacy


def find_todo(a_files: dict[str, list[Path]], b_root: Path,
              target_model: str) -> list[tuple[Path, Path]]:
    """Return (audio file, note path) pairs that need (re)transcribing."""
    target_rank = MODEL_RANK[target_model]
    by_source, legacy = scan_notes(b_root)
    todo: list[tuple[Path, Path]] = []
    for stem, paths in a_files.items():
        if len(paths) > 1:
            log.warning("Multiple files in A share the name '%s': %s -- using %s",
                        stem, [p.name for p in paths], paths[0].name)
        src = paths[0]
        match = by_source.get(src.name) or legacy.get(stem)
        if match:
            note, rank = match
            if rank < target_rank:
                todo.append((src, note))  # overwrite in place, keeping any rename
            continue
        dst = b_root / f"{stem}.md"
        if dst.exists():  # exists, but is claimed by a different audio source
            log.warning("%s already exists for a different audio source; skipping %s",
                        dst.name, src.name)
            continue
        todo.append((src, dst))
    return todo


def write_note(dst: Path, text: str, properties: dict) -> None:
    """Write a Markdown note with YAML frontmatter, atomically."""
    post = frontmatter.Post(text, **properties)
    tmp = dst.with_name(dst.name + ".tmp")
    try:
        tmp.write_text(frontmatter.dumps(post), encoding="utf-8")
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)


_RECORDED_RE = re.compile(r"(?<!\d)(\d{6})_(\d{6})(?!\d)")  # yyMMdd_HHmmss


def recorded_at(src: Path) -> datetime | None:
    """Parse a yyMMdd_HHmmss timestamp from the filename, or None if absent/invalid."""
    m = _RECORDED_RE.search(src.stem)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1) + m.group(2), "%y%m%d%H%M%S")
    except ValueError:
        return None

def format_duration(seconds: float) -> str:
    """Format seconds as H:MM:SS (or M:SS when under an hour)."""
    s = int(round(seconds))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def transcribe(src: Path, dst: Path, model, model_type: str, language: str | None) -> None:
    """Transcribe `src` with an already-loaded model and write the note to `dst`."""
    result = model.transcribe(str(src), fp16=_use_fp16(), language=language)
    text = result["text"].strip()
    segments = result.get("segments") or []
    audio_seconds = segments[-1]["end"] if segments else 0.0

    properties = {
        "audio-source": src.name,
        "model-type": model_type,
        "model-name": "whisper-open-ai",
        "transcribed": datetime.now().isoformat(timespec="minutes"),
        "audio-length": format_duration(audio_seconds),
        "audio-seconds": round(audio_seconds),
        "word-count": len(text.split()),
    }
    recorded = recorded_at(src)
    if recorded is not None:
        properties["recorded"] = recorded.isoformat(timespec="minutes")
    body = f"{text}\n\n![[{src.name}]]\n"
    write_note(dst, body, properties)


def _use_fp16() -> bool:
    """fp16 only helps on GPU; on CPU it just triggers a warning."""
    try:
        import torch
        return torch.cuda.is_available()
    except ImportError:
        return False


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder_a", type=Path, nargs="?", default=None,
                    help="folder with audio files (default: %(default)s)")
    ap.add_argument("folder_b", type=Path, nargs="?", default=None,
                    help="folder for Markdown transcripts (default: %(default)s)")
    ap.add_argument("-m", "--model", choices=list(MODEL_RANK), default="turbo",
                    help="Whisper model to use (default: %(default)s)")
    ap.add_argument("-l", "--language", default=None,
                    help="language code, e.g. 'en'; skips auto-detection and is a bit faster")
    ap.add_argument("-t", "--time-limit", type=float, metavar="MINUTES",
                    help="stop starting new files after this many minutes "
                         "(a file already in progress is allowed to finish)")
    ap.add_argument("--dry-run", action="store_true",
                    help="list what would be transcribed, change nothing")
    ap.add_argument("--log-file", type=Path, default=DEFAULT_LOG,
                    help="log file path (default: %(default)s)")
    args = vtt_config.parse_args(ap, {"audio_dir": "folder_a", "notes_dir": "folder_b",
                                      "model": "model", "language": "language",
                                      "time_limit": "time_limit"})
    vtt_config.require(ap, args, [("folder_a", "folder_a", "audio_dir"),
                                  ("folder_b", "folder_b", "notes_dir")])
    if args.model not in MODEL_RANK:  # argparse doesn't check `choices` for config values
        ap.error(f"unknown model '{args.model}' (choose from {', '.join(MODEL_RANK)})")
    return args


def run(args: argparse.Namespace) -> int:
    a, b = args.folder_a, args.folder_b
    if not a.is_dir():
        log.error("Folder A not found: %s", a)
        return 1
    b.mkdir(parents=True, exist_ok=True)

    t0 = time.monotonic()
    a_files = index_audio_by_stem(a)
    todo = find_todo(a_files, b, args.model)
    log.info("%d audio files in origin folder, %d to transcribe (model: %s)",
             len(a_files), len(todo), args.model)

    if args.dry_run:
        for src, dst in todo:
            log.info("  would transcribe: %s -> %s", src.name, dst.name)
        return 0
    if not todo:
        return 0

    log.info("Loading Whisper model '%s'...", args.model)
    model = whisper.load_model(args.model)  # load once, reuse for every file
    log.info("Model loaded (%.1fs elapsed)", time.monotonic() - t0)

    ok = failed = 0
    for src, dst in todo:
        if args.time_limit is not None and time.monotonic() - t0 > args.time_limit * 60:
            log.info("Time limit reached; stopping.")
            break
        log.info("  %s -> %s", src.name, dst.name)
        file_t0 = time.monotonic()
        try:
            transcribe(src, dst, model, args.model, args.language)
            ok += 1
            log.info("    done in %.1fs", time.monotonic() - file_t0)
        except Exception as e:
            failed += 1
            log.error("    FAILED: %s", e, exc_info=True)

    log.info("Done: %d converted, %d failed", ok, failed)
    return 1 if failed else 0


def voice_to_text_converter() -> int:
    args = parse_args()
    setup_logging(args.log_file)

    start = time.monotonic()
    log.info("=== Run started: A=%s B=%s model=%s language=%s time_limit=%s dry_run=%s ===",
             args.folder_a, args.folder_b, args.model, args.language,
             args.time_limit, args.dry_run)
    try:
        rc = run(args)
    except Exception:
        log.exception("Unhandled error")
        rc = 2
    log.info("=== Run finished: exit code %d, %.1fs ===", rc, time.monotonic() - start)
    return rc


if __name__ == "__main__":
    sys.exit(voice_to_text_converter())
