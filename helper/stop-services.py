#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Ask running services from this repository to stop.

Uses the same token-protected control socket as --replace
(common.instance.request_stop): each service recorded in
services/<name>/.instance.json is asked to shut down. Services that are
not running are reported and skipped. Exit code 0 means every requested
service acknowledged (or was already stopped); 1 means a failure.
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from common.instance import request_stop

SERVICES = ("irc", "hub", "sstp", "voice")


def stop_one(service, root=ROOT):
    directory = Path(root) / "services" / service
    if not (directory / ".instance.json").is_file():
        return "not-running"
    try:
        request_stop(directory)
    except (ConnectionError, TimeoutError):
        return "not-running"
    except (OSError, ValueError, KeyError, TypeError, UnicodeError) as error:
        return f"failed: {error}"
    return "stopping"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("services", nargs="*", choices=SERVICES,
                        help="services to stop (default: all four)")
    args = parser.parse_args(argv)
    failed = False
    for service in args.services or SERVICES:
        status = stop_one(service)
        if status == "stopping":
            print(f"{service}: 停止を要求しました")
        elif status == "not-running":
            print(f"{service}: 起動していません")
        else:
            failed = True
            print(f"{service}: {status}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
