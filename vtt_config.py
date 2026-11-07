"""Load default parameters for the toolbox scripts from a JSON file.

Every script reads `default_params.json` next to the scripts (or the file given
with --config). Precedence, highest first:

    1. command-line arguments
    2. values in the JSON file
    3. the script's built-in defaults

Keys starting with "_" (e.g. "_comment") are ignored, so the file can carry notes.
See default_params.example.json for every supported key.
"""

import argparse
import json
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = SCRIPT_DIR / "default_params.json"

PATH_KEYS = {"src", "audio_dir", "notes_dir", "archive_dir"}
KNOWN_KEYS = PATH_KEYS | {
    "settle", "ext",                            # move_audio_logs.py
    "model", "language", "time_limit",          # voice_to_text_converter.py
    "archive_days", "nas_timeout", "no_checksum",  # archive_audio_logs.py
}


def load_params(path: Path, explicit: bool, ap: argparse.ArgumentParser) -> dict:
    """Read and validate the JSON file. A missing default file is fine (returns {})."""
    if not path.is_file():
        if explicit:
            ap.error(f"config file not found: {path}")
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as e:
        ap.error(f"could not read config file {path}: {e}")
    if not isinstance(data, dict):
        ap.error(f"config file {path} must contain a JSON object")

    data = {k: v for k, v in data.items() if not k.startswith("_")}
    unknown = sorted(set(data) - KNOWN_KEYS)
    if unknown:
        ap.error(f"unknown key(s) in {path.name}: {', '.join(unknown)} "
                 f"(supported: {', '.join(sorted(KNOWN_KEYS))})")
    for key in PATH_KEYS & data.keys():
        if data[key] is not None:
            data[key] = Path(data[key]).expanduser()
    return data


def parse_args(ap: argparse.ArgumentParser, mapping: dict[str, str]) -> argparse.Namespace:
    """Add --config to `ap`, apply JSON defaults, then parse the command line.

    `mapping` maps JSON keys to this parser's argument names (dests), e.g.
    {"audio_dir": "folder_a"}. JSON keys the script doesn't use are ignored.
    """
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG,
                    help="JSON file of default parameters (default: default_params.json next to the scripts)")

    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--config", type=Path)
    known, _ = pre.parse_known_args()
    path = (known.config or DEFAULT_CONFIG).expanduser()

    params = load_params(path, explicit=known.config is not None, ap=ap)
    ap.set_defaults(**{dest: params[key] for key, dest in mapping.items() if key in params})
    args = ap.parse_args()
    args.config = path
    return args


def require(ap: argparse.ArgumentParser, args: argparse.Namespace,
            items: list[tuple[str, str, str]]) -> None:
    """Error out if any (dest, CLI name, JSON key) is still unset."""
    for dest, cli, key in items:
        if getattr(args, dest) is None:
            ap.error(f"{cli} is required: pass it on the command line or set "
                     f'"{key}" in {args.config.name}')
