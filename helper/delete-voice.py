#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Delete completed WAV and MP3 files from this installation's VOICEVOX directories."""

import argparse
import os
import stat
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from voice import manifest_path, segment_name

DONE_DIR = ROOT / "services" / "voice" / "done"
MP3_DIR = ROOT / "services" / "voice" / "mp3"


def pending(path):
    if path.suffix == ".wav":
        segment = segment_name(path.name)
        stem = segment[0] if segment else None
    else:
        stem = path.stem
    return bool(stem and os.path.lexists(manifest_path(path.parent, stem)))


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    try:
        for directory in (DONE_DIR.parent.parent, DONE_DIR.parent, DONE_DIR, MP3_DIR):
            if directory.is_symlink():
                raise OSError(f"refusing symbolic link: {directory}")
        for directory in (DONE_DIR, MP3_DIR):
            directory.mkdir(parents=True, exist_ok=True)
        files = []
        for directory, suffixes in ((DONE_DIR, (".wav", ".mp3")), (MP3_DIR, (".mp3",))):
            with os.scandir(directory) as entries:
                for entry in entries:
                    if not entry.name.endswith(suffixes):
                        continue
                    path = Path(entry.path)
                    metadata = path.stat(follow_symlinks=False)
                    if stat.S_ISREG(metadata.st_mode) and not pending(path):
                        files.append((path, metadata))
    except OSError as error:
        print(f"Cannot inspect voice directories: {error}", file=sys.stderr)
        return 1

    total = sum(metadata.st_size for _, metadata in files)
    print(f"Directories: {DONE_DIR}, {MP3_DIR}")
    print(f"Played audio files: {len(files)} ({total} bytes)")
    if not files:
        return 0
    try:
        answer = input("Delete these files? [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled.")
        return 0
    if answer not in ("y", "yes"):
        print("Cancelled.")
        return 0

    deleted = 0
    failed = 0
    for path, before in files:
        try:
            current = path.stat(follow_symlinks=False)
            if pending(path) or not stat.S_ISREG(current.st_mode) or (
                current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns
            ) != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns):
                raise OSError("file changed since confirmation")
            path.unlink()
            deleted += 1
        except OSError as error:
            print(f"Could not delete {path}: {error}", file=sys.stderr)
            failed += 1
    print(f"Deleted {deleted} file(s); {failed} failed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
