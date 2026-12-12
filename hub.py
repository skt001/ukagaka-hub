#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Independent HUB: routes IRC and SSTP events to SSTP, VOICE and IRC."""

import argparse
import json
import logging
import math
import time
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
IRC_LINE_LIMIT = 512
IRC_MODES = ("plain", "raw")
TAG_NAME_CHARS = ("abcdefghijklmnopqrstuvwxyz"
                  "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                  "0123456789_*!-")


def segments(script: str) -> list[tuple[int, str, bool]]:
    """Split SakuraScript into plain-text runs and their scopes.

    Each result is (number, text, direct). direct is True only when the
    number came from an h tag, whose number is a model ID used as-is.
    The third element lets delivery tell an h tag apart from the
    backslash 0 and backslash 1 scope switches.
    """
    result: list[tuple[int, str, bool]] = []
    scope = 0
    direct = False
    text: list[str] = []

    def flush():
        run = "".join(text)
        text.clear()
        if run.strip():
            result.append((scope, run, direct))

    i = 0
    while i < len(script):
        if script[i] != "\\":
            text.append(script[i])
            i += 1
            continue
        if i + 1 >= len(script):
            break
        nxt = script[i + 1]
        if nxt in ("\\", "%"):
            text.append(nxt)
            i += 2
            continue
        if nxt == "n":
            text.append("\n")
            i += 2
            continue
        if nxt in "01":
            flush()
            scope = int(nxt)
            direct = False
            i += 2
            continue
        if nxt == "h" and i + 2 < len(script) and script[i + 2] == "[":
            end = script.find("]", i + 3)
            if end > i + 3 and script[i + 3:end].isascii() \
                    and script[i + 3:end].isdigit():
                flush()
                scope = int(script[i + 3:end])
                direct = True
                i = end + 1
                continue
        i += 1
        while i < len(script) and script[i] in TAG_NAME_CHARS:
            i += 1
        if i < len(script) and script[i] == "[":
            end = script.find("]", i)
            if end < 0:
                i += 1
            else:
                i = end + 1
    flush()
    return result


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


def validate_sstp_event(body):
    if not isinstance(body, dict) or set(body) != {"sender", "script"}:
        raise ValueError("expected an object containing only sender and script")
    if not isinstance(body["sender"], str) or any(
            ord(char) < 32 or ord(char) == 127 for char in body["sender"]):
        raise ValueError("sender must be a string without control characters")
    if not isinstance(body["script"], str) or not body["script"] or any(
            ord(char) < 32 or ord(char) == 127 for char in body["script"]):
        raise ValueError("script must be a non-empty single line")
    return body["sender"], body["script"]


def irc_frame_size(target, text):
    prefix = f"PRIVMSG {target} :".encode("utf-8")
    return len(prefix) + len(text.encode("utf-8")) + 2


def split_irc_text(text, target):
    limit = IRC_LINE_LIMIT - len(f"PRIVMSG {target} :".encode("utf-8")) - 2
    if limit <= 0:
        raise ValueError("irc_target is too long for an IRC line")
    chunks = []
    current = ""
    current_size = 0
    for char in text:
        size = len(char.encode("utf-8"))
        if size > limit:
            raise ValueError("irc_target is too long for an IRC line")
        if current and current_size + size > limit:
            chunks.append(current)
            current, current_size = char, size
        else:
            current += char
            current_size += size
    if current:
        chunks.append(current)
    return chunks


def plain_irc_lines(sender, script):
    name = sender.strip() or "SSTP"
    lines = []
    for scope, text, _direct in segments(script):
        for line in text.split("\n"):
            stripped = line.strip()
            if stripped:
                lines.append(f"{name} {scope}> {stripped}")
    return lines


def raw_irc_lines(sender, script):
    return [script] if script else []


def irc_lines(sender, script, mode="plain"):
    if mode == "plain":
        return plain_irc_lines(sender, script)
    if mode == "raw":
        return raw_irc_lines(sender, script)
    raise ValueError(f"unknown irc_mode: {mode}")


def _attempt(server, action):
    try:
        action()
    except Exception as error:
        note_health(server, False, error)
        report(LOG, error, "Delivery failed; message not retried")
        return False
    note_health(server, True)
    return True


def deliver_sstp(server, script):
    if not getattr(server, "use_sstp", True):
        return
    def send():
        with peer("SSTP service", urlsplit(server.sstp_url).netloc, "no response or request failed"):
            post_json(server.sstp_url + "/v1/send", {"script": script}, server.timeout)
    _attempt(server, send)


def deliver(server, script):
    deliver_sstp(server, script)


def voice_model_id(server, number, direct):
    """Resolve a script number to the model ID sent to VOICE.

    An h-tag number (direct) and any number other than the scope
    switches 0 and 1 are used as-is. Scope 0 and scope 1 come from
    the backslash switches and are replaced by the configured
    voice_scope_0 and voice_scope_1 model IDs.
    """
    if direct:
        return number
    if number == 0:
        return getattr(server, "voice_scope_0", 108)
    if number == 1:
        return getattr(server, "voice_scope_1", 3)
    return number


def deliver_voice(server, script):
    if not getattr(server, "use_voice", True):
        return
    for number, text, direct in segments(script):
        model_id = voice_model_id(server, number, direct)

        def send(text=text, model_id=model_id):
            with peer("VOICE service", urlsplit(server.voice_url).netloc, "no response or request failed"):
                post_json(server.voice_url + "/v1/send",
                          {"text": text, "model_id": model_id}, server.timeout)
        _attempt(server, send)


def _wait_irc_interval(server):
    interval = getattr(server, "irc_interval", 0) or 0
    if interval <= 0:
        return
    last = getattr(server, "_irc_last_sent", None)
    if last is not None:
        wait = last + interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
    server._irc_last_sent = time.monotonic()


def deliver_irc(server, sender, script):
    if not getattr(server, "use_irc", True):
        return
    mode = getattr(server, "irc_mode", "plain")
    try:
        lines = irc_lines(sender, script, mode)
    except Exception as error:
        note_health(server, False, error)
        report(LOG, error, "IRC delivery preparation failed; message not retried")
        return
    for line in lines:
        try:
            chunks = split_irc_text(line, server.irc_target)
        except Exception as error:
            note_health(server, False, error)
            report(LOG, error, "IRC delivery preparation failed; line not retried")
            continue
        for chunk in chunks:
            _wait_irc_interval(server)

            def send(chunk=chunk):
                with peer("IRC service", urlsplit(server.irc_url).netloc, "no response or request failed"):
                    post_json(server.irc_url + "/v1/send",
                              {"target": server.irc_target, "text": chunk}, server.timeout)
            _attempt(server, send)


def process_event(server, body):
    script = script_for_event(body)
    if body["private"] and not body.get("own", False) \
            and not getattr(server, "forward_private", True):
        LOG.info("Incoming private message ignored")
        return
    deliver_sstp(server, script)
    deliver_voice(server, script)


def process_sstp_event(server, body):
    sender, script = validate_sstp_event(body)
    deliver_sstp(server, script)
    deliver_voice(server, script)
    deliver_irc(server, sender, script)


def process_simple_text(server, body):
    script = script_for_text(body)
    deliver_sstp(server, script)
    deliver_voice(server, script)


def any_output(server):
    return bool(getattr(server, "use_sstp", True) or getattr(server, "use_voice", True)
                or getattr(server, "use_irc", True))


def start_queues(server):
    queues = {}
    if getattr(server, "use_sstp", True) or getattr(server, "use_voice", True):
        queues["send.txt"] = lambda body: process_simple_text(server, body)
    if getattr(server, "use_sstp", True) or getattr(server, "use_voice", True):
        queues["events.txt"] = lambda body: process_event(server, body)
    if any_output(server):
        queues["sstp_events.txt"] = lambda body: process_sstp_event(server, body)
    return start_worker(server, queues, LOG)


class Handler(WebFiles, BaseHTTPRequestHandler):
    server_version = "UkagakaHub/1"
    service = "hub"

    def do_GET(self):
        if self.path == "/health":
            body = {
                "service": "hub", "status": "running",
                "use_sstp": bool(getattr(self.server, "use_sstp", True)),
                "use_voice": bool(getattr(self.server, "use_voice", True)),
                "use_irc": bool(getattr(self.server, "use_irc", True)),
                "sstp_url": getattr(self.server, "sstp_url", None),
                "voice_url": getattr(self.server, "voice_url", None),
                "irc_url": getattr(self.server, "irc_url", None),
                "irc_target": getattr(self.server, "irc_target", None),
                "irc_mode": getattr(self.server, "irc_mode", "plain"),
                "irc_interval": getattr(self.server, "irc_interval", 0),
                "queues": {
                    "send.txt": queue_pending_lines(self.server, "send.txt"),
                    "events.txt": queue_pending_lines(self.server, "events.txt"),
                    "sstp_events.txt": queue_pending_lines(self.server, "sstp_events.txt"),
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
        if self.path not in ("/v1/events/irc", "/v1/events/sstp", "/v1/send"):
            self.reply(404, {"error": "not found"})
            return
        if self.path == "/v1/send" and not (
                getattr(self.server, "use_sstp", True) or getattr(self.server, "use_voice", True)):
            self.reply(503, {"error": "delivery disabled"})
            return
        if self.path == "/v1/events/irc" and not (
                getattr(self.server, "use_sstp", True) or getattr(self.server, "use_voice", True)):
            self.reply(503, {"error": "delivery disabled"})
            return
        if self.path == "/v1/events/sstp" and not any_output(self.server):
            self.reply(503, {"error": "all delivery targets disabled"})
            return
        name = {"/v1/events/irc": "events.txt",
                "/v1/events/sstp": "sstp_events.txt"}.get(self.path, "send.txt")
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_BODY:
                raise ValueError("invalid Content-Length")
            body = json.loads(self.rfile.read(size))
            if self.path == "/v1/events/irc":
                script_for_event(body)
            elif self.path == "/v1/events/sstp":
                validate_sstp_event(body)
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
    parser.add_argument("--voice-url")
    parser.add_argument("--voice-scope-0", type=int,
                        help="model ID for script scope 0 (default: 108)")
    parser.add_argument("--voice-scope-1", type=int,
                        help="model ID for script scope 1 (default: 3)")
    parser.add_argument("--use-voice", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--irc-url")
    parser.add_argument("--use-irc", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--irc-target")
    parser.add_argument("--irc-mode", choices=IRC_MODES,
                        help="IRC display form for SSTP events (default: plain)")
    parser.add_argument("--irc-interval", type=float,
                        help="seconds between IRC messages from HUB delivery (default: 1)")
    parser.add_argument("--timeout", type=float)
    parser.add_argument(
        "--forward-private", action=argparse.BooleanOptionalAction, default=None,
        help="forward incoming private messages to SSTP (default: enabled)",
    )
    add_log_argument(parser)
    args = parser.parse_args(argv)
    defaults = {
        "listen_host": "0.0.0.0", "listen_port": 8090,
        "use_sstp": True, "sstp_url": "http://127.0.0.1:8092",
        "use_voice": True, "voice_url": "http://127.0.0.1:8093",
        "voice_scope_0": 108, "voice_scope_1": 3,
        "use_irc": True, "irc_url": "http://127.0.0.1:8091",
        "irc_target": "#ukagaka-hub", "irc_mode": "plain", "irc_interval": 1.0,
        "timeout": 15,
        "forward_private": True,
    }
    config, chosen, checked = load_resolved_config(parser, args.config)
    attach_config_info(args, chosen, checked, config)
    apply_section(parser, args, config, "hub", defaults, numeric={"timeout", "irc_interval"})
    for name, value in (("sstp-url", args.sstp_url), ("voice-url", args.voice_url),
                        ("irc-url", args.irc_url)):
        try:
            validate_http_url(value)
        except ValueError as error:
            parser.error(f"{name} {error}")
    if not isinstance(args.irc_target, str) or not args.irc_target.strip() or any(
            char.isspace() or ord(char) < 32 or ord(char) == 127
            for char in args.irc_target) \
            or irc_frame_size(args.irc_target, "") > IRC_LINE_LIMIT - 4:
        parser.error("irc-target must be a single target that fits an IRC line")
    if args.irc_mode not in IRC_MODES:
        parser.error("irc-mode must be plain or raw")
    if not math.isfinite(args.irc_interval) or args.irc_interval < 0:
        parser.error("irc-interval must be a non-negative finite number")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("timeout must be positive and finite")
    if min(args.voice_scope_0, args.voice_scope_1) < 0:
        parser.error("voice-scope-0 and voice-scope-1 must be non-negative model IDs")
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
    server.voice_url = args.voice_url.rstrip("/")
    server.voice_scope_0 = args.voice_scope_0
    server.voice_scope_1 = args.voice_scope_1
    server.irc_url = args.irc_url.rstrip("/")
    server.irc_target = args.irc_target
    server.irc_mode = args.irc_mode
    server.irc_interval = args.irc_interval
    server._irc_last_sent = None
    server.timeout = args.timeout
    server.use_sstp = args.use_sstp
    server.use_voice = args.use_voice
    server.use_irc = args.use_irc
    server.forward_private = args.forward_private
    stop, worker = start_queues(server)
    LOG.info("SSTP forwarding %s; VOICE forwarding %s; IRC forwarding %s (mode %s, interval %s)",
             "enabled" if args.use_sstp else "disabled",
             "enabled" if args.use_voice else "disabled",
             "enabled" if args.use_irc else "disabled",
             args.irc_mode, args.irc_interval)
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
