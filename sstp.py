#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Independent SSTP sender: raw SSTP and SSTP over HTTP input to HUB, HTTP output to the ghost."""

import argparse
import codecs
import json
import logging
import math
import re
import socket
import socketserver
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
JOIN_TIMEOUT = 10
HTTP_REASONS = {200: "OK", 400: "Bad Request", 404: "Not Found",
                405: "Method Not Allowed", 500: "Internal Server Error",
                503: "Service Unavailable"}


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
    match = re.fullmatch(r"SSTP/1\.[0-9]+ ([0-9]{3})(?: .*)?", status)
    if not match:
        raise PeerError("SSTP", target, "invalid response status")
    return int(match.group(1)), status


def validate_body(body):
    if not isinstance(body, dict) or set(body) != {"script"}:
        raise ValueError("expected an object containing only script")
    validate_script(body["script"])


def validate_event_body(body):
    if not isinstance(body, dict) or "script" not in body \
            or not set(body) <= {"sender", "script"}:
        raise ValueError("expected an object containing script and optional sender")
    validate_script(body["script"])
    sender = body.get("sender", "")
    if not isinstance(sender, str) or any(
            ord(char) < 32 or ord(char) == 127 for char in sender):
        raise ValueError("sender must be a string without control characters")
    return sender, body["script"]


def sstp_header_end(data):
    ends = []
    for terminator in (b"\r\n\r\n", b"\n\n", b"\n\r\n", b"\r\n\n", b"\r\r"):
        index = data.find(terminator)
        if index >= 0:
            ends.append(index + len(terminator))
    return min(ends) if ends else -1


def parse_sstp_request(data):
    if data.startswith(codecs.BOM_UTF8):
        data = data[len(codecs.BOM_UTF8):]
    normalized = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    # Over HTTP, Content-Length frames the body, so a trailing blank
    # line may be absent and a trailing NUL may be present. Raw input
    # reaches here only after InputHandler finds the blank line.
    normalized = normalized.rstrip(b"\x00\n")
    lines = normalized.split(b"\n") if normalized else []
    while lines and not lines[0].strip():
        lines.pop(0)
    if not lines:
        raise ValueError("expected SEND SSTP request: ''")
    try:
        request_line = lines[0].decode("ascii")
    except UnicodeDecodeError as error:
        raise ValueError("invalid SSTP request line") from error
    tokens = request_line.split()
    if (
        len(tokens) != 2
        or tokens[0] not in ("SEND", "NOTIFY")
        or re.fullmatch(r"SSTP/1\.[0-9]+", tokens[1]) is None
    ):
        raise ValueError(f"expected SEND SSTP request: {request_line!r}")
    headers = {}
    for line in lines[1:]:
        name, separator, value = line.partition(b":")
        if not separator:
            raise ValueError(f"invalid SSTP header: {line!r}")
        try:
            key = name.decode("ascii").strip().lower()
        except UnicodeDecodeError as error:
            raise ValueError(f"invalid SSTP header name: {name!r}") from error
        if not key or key in headers:
            raise ValueError(f"duplicate or empty SSTP header: {key!r}")
        headers[key] = value.lstrip()
    if "script" not in headers:
        raise ValueError("missing Script header")
    try:
        charset = headers.get("charset", b"UTF-8").decode("ascii").strip()
        codecs.lookup(charset)
        script = headers["script"].decode(charset)
        sender = headers.get("sender", b"").decode(charset)
    except (LookupError, UnicodeError) as error:
        raise ValueError(
            f"cannot decode SSTP Script with {headers.get('charset', b'UTF-8')!r}"
        ) from error
    validate_script(script)
    if any(ord(char) < 32 or ord(char) == 127 for char in sender):
        raise ValueError("SSTP Sender contains control characters")
    return script, sender


class HttpFramingError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def parse_http_head(data):
    if data.startswith(codecs.BOM_UTF8):
        data = data[len(codecs.BOM_UTF8):]
    normalized = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    lines = normalized.split(b"\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    if not lines:
        return None
    try:
        request_line = lines[0].decode("ascii")
    except UnicodeDecodeError:
        return None
    tokens = request_line.split()
    if len(tokens) != 3 or not tokens[2].startswith("HTTP/"):
        return None
    headers = {}
    for line in lines[1:]:
        if not line.strip():
            continue
        name, separator, value = line.partition(b":")
        if not separator:
            raise HttpFramingError("invalid HTTP header")
        try:
            key = name.decode("ascii").strip().lower()
        except UnicodeDecodeError as error:
            raise HttpFramingError("invalid HTTP header name") from error
        if not key or key in headers:
            raise HttpFramingError("duplicate or empty HTTP header")
        headers[key] = value.lstrip()
    return tokens[0], tokens[1], headers


def http_body_length(head):
    method, path, headers = head
    if method != "POST":
        raise HttpFramingError("expected POST SSTP over HTTP request", 405)
    if urlsplit(path).path != "/api/sstp/v1":
        raise HttpFramingError("expected POST /api/sstp/v1 SSTP over HTTP request", 404)
    raw_length = headers.get("content-length")
    if raw_length is None:
        raise HttpFramingError("missing Content-Length in SSTP over HTTP request")
    try:
        length = int(raw_length.decode("ascii").strip())
    except (UnicodeDecodeError, ValueError) as error:
        raise HttpFramingError("invalid Content-Length in SSTP over HTTP request") from error
    if not 0 < length <= MAX_BODY:
        raise HttpFramingError("SSTP over HTTP body exceeds limit")
    return length


def sstp_over_http_body(data):
    end = sstp_header_end(data)
    if end < 0:
        raise ValueError("incomplete SSTP over HTTP request")
    head = parse_http_head(data[:end])
    if head is None:
        return None
    length = http_body_length(head)
    if len(data) < end + length:
        raise ValueError("incomplete SSTP over HTTP request")
    return data[end:end + length]


class InputHandler(socketserver.BaseRequestHandler):
    def sstp_response(self, code, message):
        return (
            f"SSTP/1.1 {code} {message}\r\nCharset: UTF-8\r\n\r\n"
        ).encode("ascii")

    def send_bytes(self, response):
        try:
            self.request.sendall(response)
        except OSError as error:
            SERVER.warning("SSTP input response failed: %s", error)

    def reply(self, code, message):
        self.send_bytes(self.sstp_response(code, message))

    def reply_http(self, code, message, status=200):
        body = self.sstp_response(code, message)
        head = (
            f"HTTP/1.1 {status} {HTTP_REASONS.get(status, message)}\r\n"
            f"Content-Type: text/plain\r\nContent-Length: {len(body)}\r\n\r\n"
        ).encode("ascii")
        self.send_bytes(head + body)

    def handle(self):
        data = bytearray()
        over_http = False
        body_start = body_end = None
        self.request.settimeout(self.server.service_server.input_timeout)
        try:
            while True:
                head_end = sstp_header_end(bytes(data))
                if head_end >= 0:
                    if body_end is not None:
                        if len(data) >= body_end:
                            break
                    elif not over_http:
                        head = parse_http_head(bytes(data[:head_end]))
                        if head is None:
                            if head_end > MAX_BODY:
                                raise ValueError("SSTP request exceeds limit")
                            body_start, body_end = 0, head_end
                            break
                        over_http = True
                        if head_end > MAX_BODY:
                            raise HttpFramingError(
                                "SSTP over HTTP request exceeds limit")
                        body_start = head_end
                        body_end = head_end + http_body_length(head)
                        if len(data) >= body_end:
                            break
                part = self.request.recv(4096)
                if not part:
                    raise ValueError("connection closed before request completed")
                data.extend(part)
                if len(data) > MAX_BODY and sstp_header_end(bytes(data)) < 0:
                    raise ValueError("SSTP request exceeds limit")
            script, sender = parse_sstp_request(bytes(data[body_start:body_end]))
            service = self.server.service_server
            if not (getattr(service, "use_hub", True) or getattr(service, "use_target", True)):
                SERVER.warning("SSTP input rejected: all delivery targets disabled")
                if over_http:
                    self.reply_http(503, "Service Unavailable")
                else:
                    self.reply(503, "Service Unavailable")
                return
            if getattr(service, "use_hub", True):
                enqueue(service, "events.txt", {"sender": sender, "script": script})
            else:
                enqueue(service, "send.txt", {"script": script})
        except HttpFramingError as error:
            SERVER.warning("Invalid SSTP over HTTP request: %s", error)
            self.reply_http(error.status, HTTP_REASONS.get(error.status, "Bad Request"),
                            status=error.status)
            return
        except (ValueError, UnicodeError) as error:
            SERVER.warning("Invalid SSTP input request: %s", error)
            if over_http:
                self.reply_http(400, "Bad Request")
            else:
                self.reply(400, "Bad Request")
            return
        except OSError as error:
            report(LOG, error, "Could not enqueue SSTP input request")
            if over_http:
                self.reply_http(500, "Internal Server Error")
            else:
                self.reply(500, "Internal Server Error")
            return
        SERVER.info("Accepted SSTP input request")
        if over_http:
            self.reply_http(200, "OK")
        else:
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


def _finish_shutdown(action):
    """Run one shutdown step to completion despite interruptions.

    A signal arriving during exit becomes KeyboardInterrupt in the main
    thread. Aborting the step would skip the remaining cleanup, so the
    step is retried until it completes.
    """
    while True:
        try:
            action()
            return
        except KeyboardInterrupt:
            LOG.info("Interrupted during shutdown; continuing cleanup")


def _join_during_shutdown(thread, name):
    """Wait for a thread for at most JOIN_TIMEOUT seconds, despite interruptions."""
    deadline = time.monotonic() + JOIN_TIMEOUT
    while thread.is_alive():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            LOG.warning("%s did not stop within %ss; shutting down anyway",
                        name, JOIN_TIMEOUT)
            return
        try:
            thread.join(timeout=remaining)
        except KeyboardInterrupt:
            LOG.info("Interrupted while waiting for %s; continuing cleanup", name)


def process_send(server, body):
    validate_body(body)
    if not getattr(server, "use_target", True):
        raise RuntimeError("SSTP target disabled")
    deliver_sstp(server, body["script"])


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


def post_json(url, body, timeout):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = Request(url, data=data, headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read(MAX_BODY))


def process_event(server, body):
    if not isinstance(body, dict) or set(body) != {"sender", "script"} \
            or not isinstance(body["sender"], str) \
            or any(ord(char) < 32 or ord(char) == 127 for char in body["sender"]):
        raise ValueError("expected sender and script without control characters")
    validate_script(body["script"])
    try:
        with peer("HUB", urlsplit(server.hub_url).netloc, "no response or request failed"):
            post_json(server.hub_url + "/v1/events/sstp", body, server.timeout)
    except Exception as error:
        note_health(server, False, error)
        raise
    note_health(server, True)


def start_queues(server):
    queues = {}
    if getattr(server, "use_target", True):
        queues["send.txt"] = lambda body: process_send(server, body)
    if getattr(server, "use_hub", True):
        queues["events.txt"] = lambda body: process_event(server, body)
    return start_worker(server, queues, LOG)


def process_text(server, file, stop):
    text = file.read()
    if not text.strip():
        raise ValueError("plain text input must not be empty")
    script = "\\0" + escape_text(text) + "\\e"
    validate_script(script)
    if getattr(server, "use_hub", True):
        enqueue(server, "events.txt", {"sender": "", "script": script})
    else:
        enqueue(server, "send.txt", {"script": script})
    return True


class Handler(WebFiles, BaseHTTPRequestHandler):
    server_version = "UkagakaSSTP/1"
    service = "sstp"

    def do_GET(self):
        if self.path == "/health":
            body = {
                "service": "sstp", "status": "running",
                "use_target": bool(getattr(self.server, "use_target", True)),
                "use_hub": bool(getattr(self.server, "use_hub", True)),
                "hub_url": getattr(self.server, "hub_url", None),
                "queue_pending": {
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
        if self.path not in ("/v1/send", "/v1/events"):
            self.reply(404, {"error": "not found"})
            return
        if self.path == "/v1/send" and not getattr(self.server, "use_target", True):
            self.reply(503, {"error": "SSTP target disabled"})
            return
        if self.path == "/v1/events" and not (
                getattr(self.server, "use_hub", True)
                or getattr(self.server, "use_target", True)):
            self.reply(503, {"error": "all delivery targets disabled"})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_BODY:
                raise ValueError("invalid Content-Length")
            body = json.loads(self.rfile.read(size))
            if self.path == "/v1/events":
                sender, script = validate_event_body(body)
                if getattr(self.server, "use_hub", True):
                    enqueue(self.server, "events.txt", {"sender": sender, "script": script})
                else:
                    enqueue(self.server, "send.txt", {"script": script})
            else:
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
    parser.add_argument("--use-hub", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--hub-url")
    add_log_argument(parser)
    args = parser.parse_args(argv)
    defaults = {
        "listen_host": "0.0.0.0", "listen_port": 8092,
        "target_host": "127.0.0.1", "target_port": 9821,
        "client_host": "0.0.0.0", "client_port": 9801, "client_timeout": 5,
        "sender": "UkagakaHub", "charset": "UTF-8", "timeout": 5,
        "use_target": True, "use_hub": True, "hub_url": "http://127.0.0.1:8090",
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
        validate_http_url(args.hub_url)
    except ValueError as error:
        parser.error(f"hub-url {error}")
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
    server.use_hub = args.use_hub
    server.hub_url = args.hub_url.rstrip("/")
    input_server, input_thread = start_sstp_input(
        server, args.client_host, args.client_port
    )
    stop, worker = start_queues(server)
    text_stop = text_worker = None
    if server.use_target or server.use_hub:
        text_stop, text_worker = start_text_worker(
            server, lambda file, stop: process_text(server, file, stop), LOG
        )
    LOG.info("SSTP target %s; HUB forwarding %s",
             "enabled" if args.use_target else "disabled",
             "enabled" if args.use_hub else "disabled")
    LOG.info("SSTP API listening on %s:%d", *server.server_address)
    log_web_ui(LOG, server)
    LOG.info("SSTP input listening on %s:%d", *input_server.server_address)
    instance.on_replace(server.shutdown)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOG.info("Stopping SSTP API")
    finally:
        # Set the stop events first. The waits below can be interrupted
        # by a second signal; the workers check these events on their
        # own, so they still exit and the process releases its sockets.
        stop.set()
        if text_stop is not None:
            text_stop.set()
        _finish_shutdown(input_server.shutdown)
        _finish_shutdown(input_server.server_close)
        _join_during_shutdown(input_thread, "SSTP input thread")
        _finish_shutdown(server.server_close)
        if text_worker is not None:
            _join_during_shutdown(text_worker, "Text worker")
        _join_during_shutdown(worker, "Queue worker")


if __name__ == "__main__":
    main()
