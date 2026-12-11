#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Check the four services and the ENGINE in one view.

Reads the listen settings from the configuration file (the same candidate
order as the services: --config, ./.ukagaka, ~/.ukagaka), probes each
/health endpoint and the ENGINE /version, and prints a table with the
configured address, reachability, reported status, and the log file to
look at next. Exit code 0 means every probe answered with a running
status; 1 means at least one did not; 2 means the config could not be read.

This check always probes all four services, so in single-service use
the services that are not running are reported as failures (exit 1).
"""

import argparse
import http.client
import json
import sys
import tomllib
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from common.web_api import resolve_config

urlopen = build_opener(ProxyHandler({})).open

SERVICES = (("HUB", "hub", 8090), ("IRC", "irc", 8091),
            ("SSTP", "sstp", 8092), ("VOICE", "voice", 8093))
DEFAULT_ENGINE = "http://127.0.0.1:50021"


def load_config(explicit=None):
    chosen, _checked = resolve_config(explicit)
    if chosen is None:
        if explicit is not None:
            return None, f"configuration file not found: {explicit}"
        return {}, None
    try:
        with chosen.open("rb") as file:
            return tomllib.load(file), str(chosen)
    except (OSError, tomllib.TOMLDecodeError) as error:
        return None, f"cannot read configuration {chosen}: {error}"


def section(config, name):
    table = config.get(name, {})
    return table if isinstance(table, dict) else {}


def reach_host(listen_host):
    if listen_host in ("0.0.0.0", ""):
        return "127.0.0.1"
    if listen_host == "::":
        return "::1"
    return listen_host


def bracket(host):
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def probe(url, timeout):
    """Return (reachable, status text, healthy)."""
    try:
        with urlopen(url, timeout=timeout) as response:
            raw = response.read(65537)
            code = response.status
    except HTTPError as error:
        raw = error.read(65537)
        code = error.code
    except (OSError, http.client.HTTPException) as error:
        return False, f"到達できません: {error}", False
    try:
        body = json.loads(raw)
    except ValueError:
        body = None
    if isinstance(body, dict) and "status" in body:
        status = str(body["status"])
        return True, status, code == 200 and status == "running"
    if isinstance(body, str):
        return True, f"/version: {body}", code == 200
    return True, f"HTTP {code}", code == 200


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", help="TOML configuration file "
                        "(default: .ukagaka in current directory, then ~/.ukagaka)")
    parser.add_argument("--timeout", type=float, default=2,
                        help="probe timeout in seconds (default: 2)")
    args = parser.parse_args(argv)
    config, source = load_config(args.config)
    if config is None:
        print(source, file=sys.stderr)
        return 2
    print(f"設定ファイル: {source or '(なし、組み込み既定値)'}")
    rows = []
    healthy_all = True
    for label, name, default_port in SERVICES:
        table = section(config, name)
        listen_host = str(table.get("listen_host", "0.0.0.0"))
        listen_port = table.get("listen_port", default_port)
        if type(listen_port) is not int:
            listen_port = default_port
        url = f"http://{bracket(reach_host(listen_host))}:{listen_port}/health"
        reachable, status, healthy = probe(url, args.timeout)
        healthy_all = healthy_all and healthy
        hint = f"services/{name}/log/system.log"
        if not reachable:
            hint += "（起動と待受）"
        elif not healthy:
            hint = f"services/{name}/log/system.log, client.log"
        rows.append((label, f"{listen_host}:{listen_port}",
                     "○" if reachable else "×", status, hint))
    engine = str(section(config, "voice").get("engine", DEFAULT_ENGINE)).rstrip("/")
    reachable, status, healthy = probe(engine + "/version", args.timeout)
    healthy_all = healthy_all and healthy
    rows.append(("ENGINE", engine, "○" if reachable else "×", status,
                 "ENGINE本体の画面・ログ" if reachable else "ENGINEの起動状態"))

    width = max(len(row[0]) for row in rows)
    print(f"{'担当':<{width}}  {'設定上の待ち受け':<22} 到達  状態  次に見るもの")
    for label, listen, mark, status, hint in rows:
        print(f"{label:<{width}}  {listen:<22} {mark}    {status}  {hint}")
    return 0 if healthy_all else 1


if __name__ == "__main__":
    sys.exit(main())
