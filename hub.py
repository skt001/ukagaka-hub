#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Independent HUB: routes IRC events to an SSTP sender."""

import argparse
import json
import logging
import math
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from common.instance import service_instance
from common.web_api import add_log_argument, apply_section, attach_config_info, configure_server, enqueue, escape_text, health_tail, install_sigterm_handler, load_resolved_config, log_config_info, log_web_ui, note_health, peer, queue_pending_lines, report, resolve_log, setup_logging, start_worker, validate_http_url, WebFiles

# Configured peers are contacted directly; environment proxies
# (http_proxy and friends) must not intercept them.
urlopen = build_opener(ProxyHandler({})).open

LOG = logging.getLogger("hub.system")
MAX_BODY = 65536


def script_for_event(event):
    if not isinstance(event, dict) or not (
        {"nickname", "target", "text", "private"} <= set(event)
        <= {"nickname", "target", "text", "private", "own"}
    ):
        raise ValueError("expected nickname, target, text, and private")
    if not all(isinstance(event[key], str) and event[key].strip()
               for key in ("nickname", "target", "text")):
        raise ValueError("nickname, target and text must be non-empty strings")
    if not isinstance(event["private"], bool):
        raise ValueError("private must be a boolean")
    if not isinstance(event.get("own", False), bool):
        raise ValueError("own must be a boolean")
    if event.get("own", False):
        return "\\0" + escape_text(event["text"]) + "\\e"
    prefix = (f"[DM] {event['nickname']}: " if event["private"]
              else f"[{event['target']}] {event['nickname']}: ")
    return "\\1" + escape_text(prefix + event["text"]) + "\\e"


def post_json(url, body, timeout):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = Request(url, data=data, headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read(MAX_BODY))


def script_for_text(body):
    if not isinstance(body, dict) or set(body) != {"text"}:
        raise ValueError("expected an object containing only text")
    if not isinstance(body["text"], str) or not body["text"].strip():
        raise ValueError("text must be a non-empty string")
    return "\\0" + escape_text(body["text"]) + "\\e"


def process_event(server, body):
    script = script_for_event(body)
    if body["private"] and not body.get("own", False) and not server.forward_private:
        LOG.info("Incoming private message ignored")
        return
    deliver(server, script)


def deliver(server, script):
    try:
        with peer("SSTP service", urlsplit(server.sstp_url).netloc, "no response or request failed"):
            post_json(server.sstp_url + "/v1/send", {"script": script}, server.timeout)
    except Exception as error:
        note_health(server, False, error)
        raise
    note_health(server, True)


def start_queues(server):
    queues = {
        "send.txt": lambda body: deliver(server, script_for_text(body)),
        "events.txt": lambda body: process_event(server, body),
    } if server.use_sstp else {}
    return start_worker(server, queues, LOG)


class Handler(WebFiles, BaseHTTPRequestHandler):
    server_version = "UkagakaHub/1"
    service = "hub"

    def do_GET(self):
        if self.path == "/health":
            body = {
                "service": "hub", "status": "running",
                "use_sstp": bool(getattr(self.server, "use_sstp", True)),
                "sstp_url": getattr(self.server, "sstp_url", None),
                "queues": {
                    "send.txt": queue_pending_lines(self.server, "send.txt"),
                    "events.txt": queue_pending_lines(self.server, "events.txt"),
                },
            }
            body.update(health_tail(self.server))
            self.reply(200, body, cors=True)
        else:
            self.get_web_or_file()

    def do_POST(self):
        if not self.check_write_allowed():
            return
        if self.path.startswith("/files/"):
            self.write_file("append")
            return
        if self.path not in ("/v1/events/irc", "/v1/send"):
            self.reply(404, {"error": "not found"})
            return
        if not self.server.use_sstp:
            self.reply(503, {"error": "SSTP forwarding disabled"})
            return
        name = "events.txt" if self.path == "/v1/events/irc" else "send.txt"
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_BODY:
                raise ValueError("invalid Content-Length")
            body = json.loads(self.rfile.read(size))
            if self.path == "/v1/events/irc":
                script_for_event(body)
            else:
                script_for_text(body)
            enqueue(self.server, name, body)
        except (ValueError, UnicodeError) as error:
            self.reply(400, {"error": str(error)})
            return
        except OSError as error:
            report(LOG, error, f"Could not enqueue {name}")
            self.reply(500, {"error": "could not write queue"})
            return
        self.reply(202, {"status": "queued"})


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replace", action="store_true", help="stop the existing instance from this repository")
    parser.add_argument("--config", help="TOML configuration file (default: .ukagaka in current directory, then ~/.ukagaka)")
    parser.add_argument("--listen-host")
    parser.add_argument("--listen-port", type=int)
    parser.add_argument("--sstp-url")
    parser.add_argument("--use-sstp", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--timeout", type=float)
    parser.add_argument(
        "--forward-private", action=argparse.BooleanOptionalAction, default=None,
        help="forward incoming private messages to SSTP (default: enabled)",
    )
    add_log_argument(parser)
    args = parser.parse_args(argv)
    defaults = {
        "listen_host": "0.0.0.0", "listen_port": 8090,
        "use_sstp": True, "sstp_url": "http://127.0.0.1:8092", "timeout": 10,
        "forward_private": True,
    }
    config, chosen, checked = load_resolved_config(parser, args.config)
    attach_config_info(args, chosen, checked, config)
    apply_section(parser, args, config, "hub", defaults, numeric={"timeout"})
    try:
        validate_http_url(args.sstp_url)
    except ValueError as error:
        parser.error(f"sstp-url {error}")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("timeout must be positive and finite")
    if not 1 <= args.listen_port <= 65535 or not args.listen_host.strip() \
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in args.listen_host):
        parser.error("listen host must be a single host without whitespace "
                     "and port must be between 1 and 65535")
    args.log_levels = resolve_log(parser, args, config)
    return args


def main():
    args = parse_args()
    install_sigterm_handler()
    with service_instance("hub", args.replace) as instance:
        run(args, instance)


def run(args, instance):
    setup_logging("hub", args.log_levels)
    log_config_info(LOG, args)
    server = ThreadingHTTPServer((args.listen_host, args.listen_port), Handler)
    configure_server(server, "hub")
    server.sstp_url = args.sstp_url.rstrip("/")
    server.timeout = args.timeout
    server.use_sstp = args.use_sstp
    server.forward_private = args.forward_private
    stop, worker = start_queues(server)
    LOG.info("SSTP forwarding %s", "enabled" if args.use_sstp else "disabled")
    LOG.info("HUB API listening on %s:%d", *server.server_address)
    log_web_ui(LOG, server)
    instance.on_replace(server.shutdown)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOG.info("Stopping HUB API")
    finally:
        server.server_close()
        stop.set()
        worker.join()


if __name__ == "__main__":
    main()
