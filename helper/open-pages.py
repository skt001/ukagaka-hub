#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Print management-page URLs built from the configuration's listen ports.

Used by the Windows BAT files that open the pages, so changing a port in
.ukagaka is enough; the BAT files do not hard-code 8090-8093. Hosts that
listen on all interfaces are opened as 127.0.0.1.

Usage: open-pages.py --kind {admin,log,chat} [--config FILE]
"""

import argparse
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from common.web_api import resolve_config

SERVICES = (("hub", 8090), ("irc", 8091), ("sstp", 8092), ("voice", 8093))


def load_config(explicit=None):
    chosen, _checked = resolve_config(explicit)
    if chosen is None:
        if explicit is not None:
            return None, f"configuration file not found: {explicit}"
        return {}, None
    try:
        with chosen.open("rb") as file:
            return tomllib.load(file), None
    except (OSError, tomllib.TOMLDecodeError) as error:
        return None, f"cannot read configuration {chosen}: {error}"


def page_url(config, service, default_port, path):
    table = config.get(service, {})
    if not isinstance(table, dict):
        table = {}
    host = str(table.get("listen_host", "0.0.0.0"))
    port = table.get("listen_port", default_port)
    if type(port) is not int or not 1 <= port <= 65535:
        port = default_port
    if host in ("0.0.0.0", ""):
        host = "127.0.0.1"
    elif host == "::":
        host = "::1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{port}{path}"


def urls(config, kind):
    if kind == "chat":
        return [page_url(config, "irc", 8091, "/chat.html")]
    path = "/log.html" if kind == "log" else "/"
    return [page_url(config, service, port, path) for service, port in SERVICES]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", required=True, choices=("admin", "log", "chat"),
                        help="which pages to print")
    parser.add_argument("--config", help="TOML configuration file "
                        "(default: .ukagaka in current directory, then ~/.ukagaka)")
    args = parser.parse_args(argv)
    config, error = load_config(args.config)
    if config is None:
        print(error, file=sys.stderr)
        return 2
    for url in urls(config, args.kind):
        print(url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
