#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Start the VOICEVOX ENGINE (Windows install, or ./voicevox-run on Linux),
or reuse one already listening.

Without arguments it stays in the foreground, like the other services, and
Ctrl+C stops the engine it started. "--check" only verifies that an engine is
answering (set UKAGAKA_SKIP_ENGINE=1 to skip the check for a remote engine)."""

import json
import http.client
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

# The local ENGINE is contacted directly; environment proxies must not
# intercept it.
urlopen = build_opener(ProxyHandler({})).open

VERSION_URL = "http://127.0.0.1:50021/version"


def engine_ready():
    try:
        with urlopen(VERSION_URL, timeout=1) as response:
            return isinstance(json.load(response), str)
    except (OSError, ValueError, UnicodeError, http.client.HTTPException):
        return False


def find_windows_engines():
    appdata = os.environ.get("APPDATA")
    if not appdata:
        print("APPDATA is not set; cannot find VOICEVOX ENGINE.", file=sys.stderr)
        return None
    root = Path(appdata) / "voicevox" / "vvpp-engines"
    engines = sorted(
        manifest.parent / "run.exe"
        for manifest in root.glob("*/engine_manifest.json")
        if (manifest.parent / "run.exe").is_file()
    )
    if len(engines) != 1:
        print(f"Expected one VOICEVOX ENGINE in {root}; found {len(engines)}.",
              file=sys.stderr)
        for engine in engines:
            print(f"  {engine}", file=sys.stderr)
        print("Start the desired engine separately and set UKAGAKA_SKIP_ENGINE=1.",
              file=sys.stderr)
        return None
    return engines


def stop(process):
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def check():
    if os.environ.get("UKAGAKA_SKIP_ENGINE") == "1":
        print("VOICEVOX ENGINE check skipped.")
        return 0
    if engine_ready():
        print("VOICEVOX ENGINE is available at 127.0.0.1:50021.")
        return 0
    print("VOICEVOX ENGINE is not responding at 127.0.0.1:50021. "
          "Start it first (see helper/README.md).", file=sys.stderr)
    return 1


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["--check"]:
        return check()
    if argv:
        print("usage: start-engine.py [--check]", file=sys.stderr)
        return 2
    if engine_ready():
        print("VOICEVOX ENGINE already available at 127.0.0.1:50021.")
        return 0
    if sys.platform == "win32":
        engines = find_windows_engines()
        if engines is None:
            return 1
    else:
        link = Path(__file__).resolve().parent.parent / "voicevox-run"
        if not link.exists():
            print(f"{link} not found; run link-run.sh first.", file=sys.stderr)
            return 1
        engines = [link.resolve()]
    try:
        process = subprocess.Popen([str(engines[0]), "--port", "50021"],
                                   cwd=engines[0].parent)
    except OSError as error:
        print(f"Could not start VOICEVOX ENGINE: {error}", file=sys.stderr)
        return 1
    try:
        deadline = time.monotonic() + 60
        while not engine_ready():
            if process.poll() is not None:
                print(f"VOICEVOX ENGINE exited with code {process.returncode}.",
                      file=sys.stderr)
                return 1
            if time.monotonic() >= deadline:
                print("VOICEVOX ENGINE did not become ready within 60 seconds.",
                      file=sys.stderr)
                stop(process)
                return 1
            time.sleep(0.5)
        print("VOICEVOX ENGINE is ready at 127.0.0.1:50021. Press Ctrl+C to stop it.")
        return process.wait()
    except KeyboardInterrupt:
        print("Stopping VOICEVOX ENGINE.")
        stop(process)
        return 0


if __name__ == "__main__":
    sys.exit(main())
