#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Start the VOICEVOX ENGINE (Windows install, or ./voicevox-run on Linux),
or reuse one already listening.

Without arguments it stays in the foreground, like the other services, and
Ctrl+C stops the engine it started. "--check" only verifies that an engine is
answering (set UKAGAKA_SKIP_ENGINE=1 to skip the check for a remote engine).

The ENGINE address comes from --engine, then the [voice] engine setting of
the configuration file (.ukagaka in the current directory, the repository
root, or the home directory), then the built-in default."""

import argparse
import json
import http.client
import os
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

# The local ENGINE is contacted directly; environment proxies must not
# intercept it.
urlopen = build_opener(ProxyHandler({})).open

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENGINE = "http://127.0.0.1:50021"
VERSION_URL = DEFAULT_ENGINE + "/version"


def configured_engine(explicit=None):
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


def engine_ready(base=DEFAULT_ENGINE):
    try:
        with urlopen(base.rstrip("/") + "/version", timeout=1) as response:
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


def check(base):
    if os.environ.get("UKAGAKA_SKIP_ENGINE") == "1":
        print("VOICEVOX ENGINE check skipped.")
        return 0
    if engine_ready(base):
        print(f"VOICEVOX ENGINE is available at {base}.")
        return 0
    print(f"VOICEVOX ENGINE is not responding at {base}. "
          "Start it first (see helper/README.md).", file=sys.stderr)
    return 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true",
                        help="only verify that an ENGINE answers at the configured address")
    parser.add_argument("--engine", help="ENGINE base URL (default: [voice] engine from .ukagaka)")
    args = parser.parse_args(argv)
    base = configured_engine(args.engine)
    if args.check:
        return check(base)
    if engine_ready(base):
        print(f"VOICEVOX ENGINE already available at {base}.")
        return 0
    parts = urlsplit(base)
    port = parts.port or 50021
    if parts.hostname not in ("127.0.0.1", "localhost", "::1"):
        print(f"ENGINE at {base} is not responding and is not on this machine; "
              "start it there (see helper/README.md).", file=sys.stderr)
        return 1
    if sys.platform == "win32":
        engines = find_windows_engines()
        if engines is None:
            return 1
    else:
        link = ROOT / "voicevox-run"
        if not link.exists():
            print(f"{link} not found; run link-run.sh first.", file=sys.stderr)
            return 1
        engines = [link.resolve()]
    try:
        process = subprocess.Popen([str(engines[0]), "--port", str(port)],
                                   cwd=engines[0].parent)
    except OSError as error:
        print(f"Could not start VOICEVOX ENGINE: {error}", file=sys.stderr)
        return 1
    try:
        deadline = time.monotonic() + 60
        while not engine_ready(base):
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
        print(f"VOICEVOX ENGINE is ready at {base}. Press Ctrl+C to stop it.")
        return process.wait()
    except KeyboardInterrupt:
        print("Stopping VOICEVOX ENGINE.")
        stop(process)
        return 0


if __name__ == "__main__":
    sys.exit(main())
