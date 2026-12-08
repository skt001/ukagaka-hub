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
from urllib.request import Request, urlopen

from common.instance import service_instance
from common.web_api import add_log_argument, configure_server, enqueue, escape_text, load_config, log_web_ui, PeerError, peer, report, resolve_log, setup_logging, start_text_worker, start_worker, validate_http_url, WebFiles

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
        if nxt in "01":
            flush()
            scope = int(nxt)
            i += 2
            continue
        i += 1
        while i < len(script) and script[i] in TAG_NAME_CHARS:
            i += 1
        if i < len(script) and script[i] == "[":
            end = script.find("]", i)
            i = len(script) if end < 0 else end + 1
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
    status = bytes(data).split(b"\r\n", 1)[0].decode("ascii", "strict")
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
            if not (self.server.service_server.use_target or self.server.service_server.use_voicevox):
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
    if server.use_voicevox:
        targets = [("VOICEVOX", server.voice_requests)]
        if server.use_target:
            targets.insert(0, ("SSTP", server.sstp_requests))
        for name, requests in targets:
            try:
                requests.put_nowait(body["script"])
            except queue.Full:
                LOG.error("%s delivery queue full; message not retried", name)
        return
    elif server.use_target:
        deliver_sstp(server, body["script"])
    else:
        raise RuntimeError("all delivery targets disabled")


def deliver_sstp(server, script):
    code, status = send_sstp(server.target_host, server.target_port, server.sender,
                             server.charset, server.timeout, script)
    if code != 200:
        raise PeerError("SSTP", f"{server.target_host}:{server.target_port}", f"rejected: {status}")
    CLIENT.info("SSTP accepted request: %s", status)


def start_queues(server):
    if not server.use_target and not server.use_voicevox:
        return start_worker(server, {}, LOG)
    if not server.use_voicevox:
        return start_worker(server, {"send.txt": lambda body: process_send(server, body)}, LOG)
    if server.use_target:
        server.sstp_requests = queue.Queue(maxsize=256)
    server.voice_requests = queue.Queue(maxsize=256)
    delivery_stop = threading.Event()

    def deliver_voice(script):
        for scope, text in segments(script):
            body = json.dumps({"text": text, "scope": scope}, ensure_ascii=False).encode("utf-8")
            request = Request(server.voicevox_url + "/v1/send", data=body,
                              headers={"Content-Type": "application/json"})
            try:
                with peer("VOICEVOX", urlsplit(server.voicevox_url).netloc,
                          "request failed; message not retried"):
                    with urlopen(request, timeout=server.timeout) as response:
                        response.read(MAX_BODY)
            except (OSError, ValueError, RuntimeError, http.client.HTTPException) as error:
                report(LOG, error)

    def run_delivery(requests, send):
        while not delivery_stop.is_set():
            try:
                script = requests.get(timeout=0.25)
            except queue.Empty:
                continue
            try:
                send(script)
            except (OSError, ValueError, RuntimeError, http.client.HTTPException) as error:
                report(LOG, error, "Message not retried")
            finally:
                requests.task_done()

    destinations = [("VOICEVOX", server.voice_requests, deliver_voice)]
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
        raise ValueError("text.txt must not be empty")
    script = "\\0" + escape_text(text) + "\\e"
    validate_script(script)
    enqueue(server, "send.txt", {"script": script})
    return True


class Handler(WebFiles, BaseHTTPRequestHandler):
    server_version = "UkagakaSSTP/1"
    service = "sstp"

    def reply(self, status, body):
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self):
        if self.path == "/health":
            self.reply(200, {"service": "sstp", "status": "running"})
        else:
            self.get_web_or_file()

    def do_POST(self):
        if self.path.startswith("/files/"):
            self.write_file("append")
            return
        if self.path != "/v1/send":
            self.reply(404, {"error": "not found"})
            return
        if not (self.server.use_target or self.server.use_voicevox):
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

    def do_PUT(self):
        self.write_file("replace")

    def do_DELETE(self):
        self.write_file("delete")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replace", action="store_true", help="stop the existing instance from this repository")
    parser.add_argument("--config", help="TOML configuration file (default: .ukagaka in current directory)")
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
    parser.add_argument("--use-voicevox", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--voicevox-url")
    add_log_argument(parser)
    args = parser.parse_args(argv)
    defaults = {
        "listen_host": "127.0.0.1", "listen_port": 8092,
        "target_host": "127.0.0.1", "target_port": 9821,
        "client_host": "127.0.0.1", "client_port": 9801, "client_timeout": 5,
        "sender": "UkagakaHub", "charset": "UTF-8", "timeout": 5,
        "use_target": True, "use_voicevox": False, "voicevox_url": "http://127.0.0.1:8093",
    }
    path = Path(args.config if args.config is not None else ".ukagaka")
    config = load_config(parser, path, args.config is not None)
    section = config.get("sstp", {})
    if not isinstance(section, dict):
        parser.error("[sstp] must be a table")
    for key, value in section.items():
        if key not in defaults:
            parser.error(f"unknown [sstp] setting: {key}")
        expected = type(defaults[key])
        if not (
            type(value) is expected
            or key in ("timeout", "client_timeout") and type(value) is float
        ):
            parser.error(f"invalid type for [sstp].{key}")
    for key, default in defaults.items():
        if getattr(args, key) is None:
            setattr(args, key, section.get(key, default))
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
    try:
        validate_http_url(args.voicevox_url)
    except ValueError as error:
        parser.error(f"voicevox-url {error}")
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
    with service_instance("sstp", args.replace) as instance:
        run(args, instance)


def run(args, instance):
    setup_logging("sstp", args.log_levels)
    server = ThreadingHTTPServer((args.listen_host, args.listen_port), Handler)
    configure_server(server, "sstp")
    server.target_host = args.target_host
    server.target_port = args.target_port
    server.input_timeout = args.client_timeout
    server.sender = args.sender
    server.charset = args.charset
    server.timeout = args.timeout
    server.use_target = args.use_target
    server.use_voicevox = args.use_voicevox
    server.voicevox_url = args.voicevox_url.rstrip("/")
    input_server, input_thread = start_sstp_input(
        server, args.client_host, args.client_port
    )
    stop, worker = start_queues(server)
    text_stop = text_worker = None
    if server.use_target or server.use_voicevox:
        text_stop, text_worker = start_text_worker(
            server, lambda file, stop: process_text(server, file, stop), LOG
        )
    LOG.info("SSTP target %s; VOICEVOX forwarding %s",
             "enabled" if args.use_target else "disabled",
             "enabled" if args.use_voicevox else "disabled")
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
