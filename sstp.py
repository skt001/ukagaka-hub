#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Independent SSTP sender and HTTP endpoint."""

import argparse
import codecs
import http.client
import json
import logging
import math
import queue
import re
import socket
import socketserver
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from common.instance import service_instance
from common.web_api import add_log_argument, apply_section, attach_config_info, configure_server, enqueue, escape_text, health_tail, install_sigterm_handler, load_resolved_config, log_config_info, log_web_ui, note_health, PeerError, peer, queue_pending_lines, report, resolve_log, setup_logging, start_text_worker, start_worker, validate_http_url, WebFiles

# Configured peers are contacted directly; environment proxies
# (http_proxy and friends) must not intercept them.
urlopen = build_opener(ProxyHandler({})).open

LOG = logging.getLogger("sstp.system")
CLIENT = logging.getLogger("sstp.client")
SERVER = logging.getLogger("sstp.server")
MAX_BODY = 65536
TAG_NAME_CHARS = ("abcdefghijklmnopqrstuvwxyz"
                  "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                  "0123456789_*!-")


def segments(script: str) -> list[tuple[int, str]]:
    """Split SakuraScript into plain-text runs and their scopes."""
    result: list[tuple[int, str]] = []
    scope = 0
    text: list[str] = []

    def flush():
        run = "".join(text)
        text.clear()
        if run.strip():
            result.append((scope, run))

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
        if nxt == "n":  # escape_text()'s newline encoding, not a tag name
            text.append("\n")
            i += 2
            continue
        if nxt in "01":
            flush()
            scope = int(nxt)
            i += 2
            continue
        if nxt == "h" and i + 2 < len(script) and script[i + 2] == "[":
            # Extension for VOICE連携: \h[<style ID>] speaks with that
            # VOICEVOX style directly. IDs 0 and 1 keep the main/sub
            # alias meaning of \0 and \1 (see voice.validate_body).
            end = script.find("]", i + 3)
            if end > i + 3 and script[i + 3:end].isascii() \
                    and script[i + 3:end].isdigit():
                flush()
                scope = int(script[i + 3:end])
                i = end + 1
                continue
        i += 1
        while i < len(script) and script[i] in TAG_NAME_CHARS:
            i += 1
        if i < len(script) and script[i] == "[":
            end = script.find("]", i)
            if end < 0:
                # Unclosed tag: drop only the bracket and keep speaking
                # the rest instead of swallowing it as tag arguments.
                i += 1
            else:
                i = end + 1
    flush()
    return result


def validate_script(script):
    if not isinstance(script, str) or not script or any(
        ord(char) < 32 or ord(char) == 127 for char in script
    ):
        raise ValueError("script must be a non-empty single line")


def send_sstp(host, port, sender, charset, timeout, script):
    validate_script(script)
    if any(ord(char) < 32 or ord(char) == 127 for char in sender):
        raise ValueError("sender contains control characters")
    request = (
        f"SEND SSTP/1.1\r\nSender: {sender}\r\nScript: {script}\r\n"
        f"Charset: {charset}\r\n\r\n"
    ).encode(charset)
    target = f"{host}:{port}"
    with peer("SSTP", target, "connect failed"):
        conn = socket.create_connection((host, port), timeout=timeout)
    with conn:
        conn.settimeout(timeout)
        data = bytearray()
        with peer("SSTP", target, "no response"):
            conn.sendall(request)
            while b"\r\n\r\n" not in data:
                part = conn.recv(4096)
                if not part:
                    raise PeerError("SSTP", target, "connection closed before response completed")
                data.extend(part)
                if len(data) > MAX_BODY:
                    raise PeerError("SSTP", target, "response exceeds limit")
    try:
        status = bytes(data).split(b"\r\n", 1)[0].decode("ascii", "strict")
    except UnicodeDecodeError as error:
        raise PeerError("SSTP", target, "invalid response status") from error
    match = re.fullmatch(r"SSTP/1\.[01] ([0-9]{3})(?: .*)?", status)
    if not match:
        raise PeerError("SSTP", target, "invalid response status")
    return int(match.group(1)), status


def validate_body(body):
    if not isinstance(body, dict) or set(body) != {"script"}:
        raise ValueError("expected an object containing only script")
    validate_script(body["script"])


def parse_sstp_request(data):
    if not data.endswith(b"\r\n\r\n"):
        raise ValueError("incomplete SSTP request")
    lines = data[:-4].split(b"\r\n")
    try:
        request_line = lines[0].decode("ascii")
    except UnicodeDecodeError as error:
        raise ValueError("invalid SSTP request line") from error
    if re.fullmatch(r"SEND SSTP/1\.[0-9]+", request_line) is None:
        raise ValueError("expected SEND SSTP request")
    headers = {}
    for line in lines[1:]:
        name, separator, value = line.partition(b":")
        if not separator:
            raise ValueError("invalid SSTP header")
        try:
            key = name.decode("ascii").strip().lower()
        except UnicodeDecodeError as error:
            raise ValueError("invalid SSTP header name") from error
        if not key or key in headers:
            raise ValueError("duplicate or empty SSTP header")
        headers[key] = value.lstrip()
    if "script" not in headers:
        raise ValueError("missing Script header")
    try:
        charset = headers.get("charset", b"UTF-8").decode("ascii").strip()
        codecs.lookup(charset)
        script = headers["script"].decode(charset)
    except (LookupError, UnicodeError) as error:
        raise ValueError(
            f"cannot decode SSTP Script with {headers.get('charset', b'UTF-8')!r}"
        ) from error
    validate_script(script)
    return script


class InputHandler(socketserver.BaseRequestHandler):
    def reply(self, code, message):
        response = (
            f"SSTP/1.1 {code} {message}\r\nCharset: UTF-8\r\n\r\n"
        ).encode("ascii")
        try:
            self.request.sendall(response)
        except OSError as error:
            SERVER.warning("SSTP input response failed: %s", error)

    def handle(self):
        data = bytearray()
        self.request.settimeout(self.server.service_server.input_timeout)
        try:
            while b"\r\n\r\n" not in data:
                part = self.request.recv(4096)
                if not part:
                    raise ValueError("connection closed before request completed")
                data.extend(part)
                if len(data) > MAX_BODY:
                    raise ValueError("SSTP request exceeds limit")
            script = parse_sstp_request(bytes(data[:data.index(b"\r\n\r\n") + 4]))
            if not (self.server.service_server.use_target or self.server.service_server.use_voice):
                SERVER.warning("SSTP input rejected: all delivery targets disabled")
                self.reply(503, "Service Unavailable")
                return
            enqueue(self.server.service_server, "send.txt", {"script": script})
        except (ValueError, UnicodeError) as error:
            SERVER.warning("Invalid SSTP input request: %s", error)
            self.reply(400, "Bad Request")
            return
        except OSError as error:
            report(LOG, error, "Could not enqueue SSTP input request")
            self.reply(500, "Internal Server Error")
            return
        SERVER.info("Accepted SSTP input request")
        self.reply(200, "OK")


class SSTPInputServer(socketserver.ThreadingTCPServer):
    daemon_threads = True


def start_sstp_input(server, host, port):
    input_server = SSTPInputServer((host, port), InputHandler)
    input_server.service_server = server
    thread = threading.Thread(
        target=input_server.serve_forever, name="sstp-input-server"
    )
    thread.start()
    return input_server, thread


def process_send(server, body):
    validate_body(body)
    if server.use_voice:
        targets = [("VOICE", server.voice_requests)]
        if server.use_target:
            targets.insert(0, ("SSTP", server.sstp_requests))
        for name, requests in targets:
            try:
                requests.put_nowait(body["script"])
            except queue.Full:
                dropped = getattr(server, "delivery_dropped", None)
                if dropped is None:
                    dropped = server.delivery_dropped = {}
                dropped[name] = dropped.get(name, 0) + 1
                LOG.error("%s delivery queue full; message not retried", name)
        return
    elif server.use_target:
        deliver_sstp(server, body["script"])
    else:
        raise RuntimeError("all delivery targets disabled")


def deliver_sstp(server, script):
    try:
        code, status = send_sstp(server.target_host, server.target_port, server.sender,
                                 server.charset, server.timeout, script)
        if code != 200:
            raise PeerError("SSTP", f"{server.target_host}:{server.target_port}", f"rejected: {status}")
    except Exception as error:
        note_health(server, False, error)
        raise
    note_health(server, True)
    CLIENT.info("SSTP accepted request: %s", status)


def start_queues(server):
    if not server.use_target and not server.use_voice:
        return start_worker(server, {}, LOG)
    if not server.use_voice:
        return start_worker(server, {"send.txt": lambda body: process_send(server, body)}, LOG)
    if server.use_target:
        server.sstp_requests = queue.Queue(maxsize=256)
    server.voice_requests = queue.Queue(maxsize=256)
    delivery_stop = threading.Event()

    def deliver_voice(script):
        failed = False
        for scope, text in segments(script):
            body = json.dumps({"text": text, "scope": scope}, ensure_ascii=False).encode("utf-8")
            request = Request(server.voice_url + "/v1/send", data=body,
                              headers={"Content-Type": "application/json"})
            try:
                with peer("VOICE", urlsplit(server.voice_url).netloc,
                          "request failed; message not retried"):
                    with urlopen(request, timeout=server.timeout) as response:
                        response.read(MAX_BODY)
            except (OSError, ValueError, RuntimeError, http.client.HTTPException) as error:
                failed = True
                note_health(server, False, error)
                report(LOG, error)
        if not failed:
            note_health(server, True)

    def run_delivery(requests, send):
        while not delivery_stop.is_set():
            try:
                script = requests.get(timeout=0.25)
            except queue.Empty:
                continue
            try:
                send(script)
            except (OSError, ValueError, RuntimeError, http.client.HTTPException) as error:
                note_health(server, False, error)
                report(LOG, error, "Message not retried")
            finally:
                requests.task_done()

    destinations = [("VOICE", server.voice_requests, deliver_voice)]
    if server.use_target:
        destinations.insert(0, ("SSTP", server.sstp_requests, lambda script: deliver_sstp(server, script)))
    threads = [
        threading.Thread(target=run_delivery, args=(requests, send), name=f"sstp-{name.lower()}-sender")
        for name, requests, send in destinations
    ]
    for thread in threads:
        thread.start()
    input_stop, worker = start_worker(server, {"send.txt": lambda body: process_send(server, body)}, LOG)

    class Workers:
        def set(self):
            input_stop.set()

        def join(self):
            worker.join()
            delivery_stop.set()
            for thread in threads:
                thread.join()
            for name, requests, _ in destinations:
                if not requests.empty():
                    LOG.warning("%s messages remain undelivered on shutdown", name)

    workers = Workers()
    return workers, workers


def process_text(server, file, stop):
    text = file.read()
    if not text.strip():
        raise ValueError("plain text input must not be empty")
    script = "\\0" + escape_text(text) + "\\e"
    validate_script(script)
    enqueue(server, "send.txt", {"script": script})
    return True


class Handler(WebFiles, BaseHTTPRequestHandler):
    server_version = "UkagakaSSTP/1"
    service = "sstp"

    def do_GET(self):
        if self.path == "/health":
            dropped = getattr(self.server, "delivery_dropped", {}) or {}
            queues = {}
            for label, attr in (("SSTP", "sstp_requests"), ("VOICE", "voice_requests")):
                pending_queue = getattr(self.server, attr, None)
                queues[label.lower()] = {
                    "pending": pending_queue.qsize() if pending_queue is not None else 0,
                    "capacity": 256,
                    "dropped_full": dropped.get(label, 0),
                }
            body = {
                "service": "sstp", "status": "running",
                "use_target": bool(getattr(self.server, "use_target", True)),
                "use_voice": bool(getattr(self.server, "use_voice", True)),
                "delivery_queues": queues,
                "queue_pending": {
                    "send.txt": queue_pending_lines(self.server, "send.txt"),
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
        if self.path != "/v1/send":
            self.reply(404, {"error": "not found"})
            return
        if not (self.server.use_target or self.server.use_voice):
            self.reply(503, {"error": "all delivery targets disabled"})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_BODY:
                raise ValueError("invalid Content-Length")
            body = json.loads(self.rfile.read(size))
            validate_body(body)
            enqueue(self.server, "send.txt", body)
        except (ValueError, UnicodeError) as error:
            self.reply(400, {"error": str(error)})
            return
        except OSError as error:
            report(logging.getLogger(f"{self.service}.system"), error, "Could not enqueue request")
            self.reply(500, {"error": "could not write queue"})
            return
        self.reply(202, {"status": "queued"})


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replace", action="store_true", help="stop the existing instance from this repository")
    parser.add_argument("--config", help="TOML configuration file (default: .ukagaka in current directory, then ~/.ukagaka)")
    parser.add_argument("--listen-host")
    parser.add_argument("--listen-port", type=int)
    parser.add_argument("--target-host")
    parser.add_argument("--target-port", type=int)
    parser.add_argument("--client-host")
    parser.add_argument("--client-port", type=int)
    parser.add_argument("--client-timeout", type=float)
    parser.add_argument("--sender")
    parser.add_argument("--charset")
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--use-target", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--use-voice", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--voice-url")
    add_log_argument(parser)
    args = parser.parse_args(argv)
    defaults = {
        "listen_host": "0.0.0.0", "listen_port": 8092,
        "target_host": "127.0.0.1", "target_port": 9821,
        "client_host": "0.0.0.0", "client_port": 9801, "client_timeout": 5,
        "sender": "UkagakaHub", "charset": "UTF-8", "timeout": 5,
        "use_target": True, "use_voice": True, "voice_url": "http://127.0.0.1:8093",
    }
    config, chosen, checked = load_resolved_config(parser, args.config)
    attach_config_info(args, chosen, checked, config)
    apply_section(parser, args, config, "sstp", defaults, numeric={"timeout", "client_timeout"})
    ports = (args.target_port, args.client_port, args.listen_port)
    if (
        not math.isfinite(args.timeout) or args.timeout <= 0
        or not math.isfinite(args.client_timeout) or args.client_timeout <= 0
        or not all(1 <= port <= 65535 for port in ports)
    ):
        parser.error("timeouts and ports must be positive and valid")
    if any(not value.strip() for value in (
        args.listen_host, args.target_host, args.client_host, args.sender, args.charset,
    )):
        parser.error("hosts, sender and charset must be non-empty")
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127
           for value in (args.listen_host, args.target_host, args.client_host)
           for c in value):
        parser.error("hosts must be single hosts without whitespace")
    try:
        validate_http_url(args.voice_url)
    except ValueError as error:
        parser.error(f"voice-url {error}")
    try:
        codecs.lookup(args.charset)
    except LookupError:
        parser.error(f"unknown charset: {args.charset}")
    if any(ord(char) < 32 or ord(char) == 127 for char in args.sender):
        parser.error("sender cannot contain control characters")
    args.log_levels = resolve_log(parser, args, config)
    return args


def main():
    args = parse_args()
    install_sigterm_handler()
    with service_instance("sstp", args.replace) as instance:
        run(args, instance)


def run(args, instance):
    setup_logging("sstp", args.log_levels)
    log_config_info(LOG, args)
    server = ThreadingHTTPServer((args.listen_host, args.listen_port), Handler)
    configure_server(server, "sstp")
    server.target_host = args.target_host
    server.target_port = args.target_port
    server.input_timeout = args.client_timeout
    server.sender = args.sender
    server.charset = args.charset
    server.timeout = args.timeout
    server.use_target = args.use_target
    server.use_voice = args.use_voice
    server.voice_url = args.voice_url.rstrip("/")
    input_server, input_thread = start_sstp_input(
        server, args.client_host, args.client_port
    )
    stop, worker = start_queues(server)
    text_stop = text_worker = None
    if server.use_target or server.use_voice:
        text_stop, text_worker = start_text_worker(
            server, lambda file, stop: process_text(server, file, stop), LOG
        )
    LOG.info("SSTP target %s; VOICE forwarding %s",
             "enabled" if args.use_target else "disabled",
             "enabled" if args.use_voice else "disabled")
    LOG.info("SSTP API listening on %s:%d", *server.server_address)
    log_web_ui(LOG, server)
    LOG.info("SSTP input listening on %s:%d", *input_server.server_address)
    instance.on_replace(server.shutdown)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOG.info("Stopping SSTP API")
    finally:
        input_server.shutdown()
        input_server.server_close()
        input_thread.join()
        server.server_close()
        if text_stop is not None and text_worker is not None:
            text_stop.set()
            text_worker.join()
        stop.set()
        worker.join()


if __name__ == "__main__":
    main()
