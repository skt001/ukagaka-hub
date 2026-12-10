#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Put self-announcing VOICEVOX sample texts in the voice.py text queue.

The engine's /speakers endpoint supplies character names, styles and IDs.
By default, one text per character uses its ノーマル style (or its first
style). With --all-styles, one text is queued per style. The VOICEVOX
service synthesizes and plays the samples using its configured engine.

Usage:
  uv run helper/voice-sample.py [--out DIR] [--engine URL] [--all-styles]

Exit codes: 0 all samples written, 1 engine or file failure.
"""
import argparse
import http.client
import json
import os
import re
import sys
import tempfile
import tomllib
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from voice import ENGINE_TIMEOUT, segment_name

# The ENGINE is contacted directly; environment proxies must not intercept it.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

DEFAULT_ENGINE = "http://localhost:50021"


def configured_engine(explicit=None):
    """--engine wins; otherwise [voice] engine from the first .ukagaka found."""
    if explicit:
        return explicit.rstrip("/")
    candidates = [Path(".ukagaka"), ROOT / ".ukagaka"]
    try:
        candidates.append(Path.home() / ".ukagaka")
    except RuntimeError:
        pass
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            with candidate.open("rb") as file:
                config = tomllib.load(file)
        except (OSError, tomllib.TOMLDecodeError):
            continue
        value = config.get("voice", {}).get("engine") if isinstance(config, dict) else None
        if isinstance(value, str) and value.strip():
            return value.rstrip("/")
        return DEFAULT_ENGINE
    return DEFAULT_ENGINE


def get_speakers(engine: str) -> list[dict]:
    with _OPENER.open(f"{engine}/speakers",
                      timeout=ENGINE_TIMEOUT) as r:
        return json.load(r)


def entries(speakers: list[dict],
            all_styles: bool) -> list[tuple[str, str, int]]:
    """(character, style, style_id) per sample, in /speakers order."""
    result = []
    for speaker in speakers:
        styles = speaker["styles"]
        if not all_styles:
            normal = [s for s in styles if s["name"] == "ノーマル"]
            styles = normal[:1] or styles[:1]
        for style in styles:
            result.append((speaker["name"], style["name"],
                           style["id"]))
    return result


def filename_part(value: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).rstrip(" .") or "_"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Write self-announcing sample texts to the VOICEVOX queue.")
    parser.add_argument("--out", dest="out_dir",
                        default=ROOT / "services" / "voice" / "txt",
                        help="text queue folder to write into "
                             "(default services/voice/txt)")
    parser.add_argument("--engine", default=None,
                        help="VOICEVOX ENGINE base URL "
                             "(default: [voice] engine from .ukagaka, "
                             "else http://localhost:50021)")
    parser.add_argument("--all-styles", action="store_true",
                        help="one sample per style, not per character")
    args = parser.parse_args()
    args.engine = configured_engine(args.engine)

    out_dir = Path(args.out_dir)
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(f"cannot create output directory {out_dir}: {e}", file=sys.stderr)
        return 1
    try:
        speakers = get_speakers(args.engine.rstrip("/"))
        samples = entries(speakers, args.all_styles)
    except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException) as e:
        print(f"cannot read speakers from {args.engine}: {e}",
              file=sys.stderr)
        return 1

    if len(samples) > 999:
        print("More than 999 samples; three-digit sequence numbers are insufficient.",
              file=sys.stderr)
        return 1
    names = []
    try:
        for i, (character, style, style_id) in enumerate(samples, start=1):
            if not isinstance(character, str) or not character or \
                    not isinstance(style, str) or not style or \
                    type(style_id) is not int or style_id < 0:
                raise ValueError(f"invalid speaker or style at entry {i}")
            name = f"{i:03d}_{filename_part(character)}_{filename_part(style)}_{style_id}.txt"
            if len(os.fsencode(name[:-4])) > 235:
                raise ValueError(f"filename too long at entry {i}")
            names.append(name)
        if len(set(names)) != len(names):
            raise ValueError("duplicate sample filenames")
        for name in names:
            stem = Path(name).stem
            candidates = [out_dir / name]
            if out_dir.resolve() == (ROOT / "services" / "voice" / "txt").resolve():
                base = out_dir.parent
                candidates.extend(
                    base / directory / filename
                    for directory in ("mp3", "done")
                    for filename in (name, f".{stem}.segments.json", f"{stem}.mp3")
                )
                for directory in ("wav", "mp3", "done"):
                    folder = base / directory
                    if folder.exists():
                        candidates.extend(
                            path for path in folder.iterdir()
                            if (segment := segment_name(path.name)) and segment[0] == stem
                        )
            for path in candidates:
                if path.exists() or path.is_symlink():
                    raise FileExistsError(f"sample destination already exists: {path}")
    except (OSError, ValueError) as e:
        print(f"cannot queue samples: {e}", file=sys.stderr)
        return 1

    for i, ((character, style, style_id), name) in enumerate(zip(samples, names), start=1):
        text = f"{i:03d}番、{character}、{style}、モデル番号{style_id}です。"
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=out_dir,
                                             prefix=".tmp-", delete=False) as temporary:
                tmp = Path(temporary.name)
                temporary.write(text)
            os.link(tmp, out_dir / name)
        except OSError as e:
            print(f"cannot queue entry {i} ({character}): {e}", file=sys.stderr)
            return 1
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
        print(f"entry {i}: {character} / {style} (id {style_id}) "
              f"-> {out_dir / name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
