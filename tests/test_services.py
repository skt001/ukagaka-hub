import argparse
import asyncio
import contextlib
import http.client
import io
import importlib.util
import json
import logging
import os
import sys
import socket
import socketserver
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

# Tests talk to loopback services directly; environment proxies must not intercept.
urlopen = build_opener(ProxyHandler({})).open


ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hub = load("hub")
irc = load("irc")
sstp = load("sstp")
web_api = sys.modules["common.web_api"]


def post(url, data):
    request = Request(url, data=json.dumps(data).encode(), headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=3) as response:
        return response.status, json.loads(response.read())


class SilentSSTP(socketserver.BaseRequestHandler):
    def handle(self):
        time.sleep(1)


class FakeSSTP(socketserver.BaseRequestHandler):
    messages = []
    response = b"SSTP/1.1 200 OK\r\n\r\n"

    def handle(self):
        data = bytearray()
        while b"\r\n\r\n" not in data:
            part = self.request.recv(4096)
            if not part:
                return
            data.extend(part)
        self.messages.append(bytes(data))
        self.request.sendall(self.response)


class FakeSSTP14(FakeSSTP):
    response = b"SSTP/1.4 200 OK\r\nCharset: UTF-8\r\n\r\n"


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def queues(self, server, module):
        if module is hub:
            server.use_sstp = True
            if not hasattr(server, "use_voice"):
                server.use_voice = False
                server.voice_url = "http://127.0.0.1:1"
            if not hasattr(server, "use_irc"):
                server.use_irc = False
                server.irc_url = "http://127.0.0.1:1"
                server.irc_target = "#test"
            if not hasattr(server, "irc_mode"):
                server.irc_mode = "plain"
            if not hasattr(server, "irc_interval"):
                server.irc_interval = 0
        elif module is sstp:
            server.use_target = True
            server.use_hub = False
            server.hub_url = "http://127.0.0.1:1"
        root = Path(self.directory.name) / module.__name__
        (root / "api").mkdir(parents=True)
        server.file_root = root
        server.file_lock = threading.Lock()
        stop, thread = module.start_queues(server)
        self.addCleanup(thread.join)
        self.addCleanup(stop.set)

    def wait_messages(self, count):
        deadline = time.monotonic() + 5
        while len(FakeSSTP.messages) < count and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertGreaterEqual(len(FakeSSTP.messages), count)

    def test_queue_reads_are_logged_once_per_consumed_batch(self):
        root = Path(self.directory.name)
        (root / "api").mkdir()
        server = SimpleNamespace(file_root=root, file_lock=threading.Lock())
        received = []
        logger = logging.getLogger("file-log-test.system")
        with self.assertLogs("file-log-test.server", level="INFO") as logs:
            stop, thread = web_api.start_worker(server, {"command.txt": received.append}, logger)
            try:
                path = root / "api" / "command.txt"
                path.write_text('{"line":"private', encoding="utf-8")
                time.sleep(0.6)
                self.assertEqual(logs.records, [])
                with path.open("a", encoding="utf-8") as file:
                    file.write('"}\n')
                deadline = time.monotonic() + 3
                while len(received) < 1 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(len(received), 1)
                web_api.enqueue(server, "command.txt", {"line": "second"})
                while len(received) < 2 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(len(received), 2)
                time.sleep(0.3)
            finally:
                stop.set()
                thread.join(3)
        self.assertEqual([record.getMessage() for record in logs.records],
                         ["Reading api/command.txt", "Reading api/command.txt"])
        self.assertLess(logs.records[0].created, logs.records[1].created)

    def test_plain_file_read_is_logged_without_content(self):
        root = Path(self.directory.name)
        (root / "api" / "text.d").mkdir(parents=True)
        server = SimpleNamespace(file_root=root, file_lock=threading.Lock())
        path = root / "api" / "text.d" / "0001.txt"
        path.write_text("private content", encoding="utf-8")
        logger = logging.getLogger("plain-log-test.system")
        with self.assertLogs("plain-log-test.server", level="INFO") as logs:
            stop, thread = web_api.start_text_worker(server, lambda file, stop: bool(file.read()), logger)
            try:
                deadline = time.monotonic() + 3
                while path.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertFalse(path.exists())
            finally:
                stop.set()
                thread.join(3)
        self.assertEqual([record.getMessage() for record in logs.records], ["Reading api/text.d/0001.txt"])

    def test_plain_spool_processes_files_in_name_order(self):
        root = Path(self.directory.name)
        (root / "api" / "text.d").mkdir(parents=True)
        server = SimpleNamespace(file_root=root, file_lock=threading.Lock())
        spool = root / "api" / "text.d"
        (spool / "0002.txt").write_text("second", encoding="utf-8")
        (spool / "0001.txt").write_text("first", encoding="utf-8")
        seen = []
        stop, thread = web_api.start_text_worker(
            server, lambda file, stop: seen.append(file.read()) or True,
            logging.getLogger("spool-test"))
        try:
            deadline = time.monotonic() + 3
            while len(seen) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
        finally:
            stop.set()
            thread.join(3)
        self.assertEqual(seen, ["first", "second"])
        self.assertEqual(list(spool.glob("*.txt")), [])

    def test_plain_sstp_file_is_converted_and_consumed(self):
        FakeSSTP.messages = []
        ghost = self.serve(socketserver.TCPServer(("127.0.0.1", 0), FakeSSTP))
        server = ThreadingHTTPServer(("127.0.0.1", 0), sstp.Handler)
        self.addCleanup(server.server_close)
        server.target_host, server.target_port = ghost.server_address
        server.sender, server.charset, server.timeout = "test", "UTF-8", 2
        self.queues(server, sstp)
        stop, thread = web_api.start_text_worker(
            server, lambda file, stop: sstp.process_text(server, file, stop), sstp.LOG
        )
        self.addCleanup(thread.join)
        self.addCleanup(stop.set)
        path = server.file_root / "api" / "text.txt"
        path.write_text("hello\\world%\nnext", encoding="utf-8")
        self.wait_messages(1)
        self.assertIn(b"Script: \\0hello\\\\world\\%\\nnext\\e\r\n", FakeSSTP.messages[0])
        self.assertFalse(path.exists())

    def test_sstp_input_joins_existing_queue_and_returns_before_delivery(self):
        FakeSSTP.messages = []
        ghost = self.serve(socketserver.TCPServer(("127.0.0.1", 0), FakeSSTP))
        server = ThreadingHTTPServer(("127.0.0.1", 0), sstp.Handler)
        self.addCleanup(server.server_close)
        server.target_host, server.target_port = ghost.server_address
        server.sender, server.charset, server.timeout = "test", "UTF-8", 2
        server.input_timeout = 2
        server.use_hub = False
        self.queues(server, sstp)
        input_server, thread = sstp.start_sstp_input(server, "127.0.0.1", 0)
        self.addCleanup(thread.join)
        self.addCleanup(input_server.server_close)
        self.addCleanup(input_server.shutdown)

        with socket.create_connection(input_server.server_address, timeout=2) as conn:
            conn.sendall(
                "SEND SSTP/1.1\r\n"
                "Sender: outside\r\n"
                "Script: \\0こんにちは\\e\r\n"
                "Charset: UTF-8\r\n\r\n"
                .encode()
            )
            response = conn.recv(4096)

        self.assertTrue(response.startswith(b"SSTP/1.1 200 OK\r\n"))
        self.wait_messages(1)
        self.assertIn(
            b"Script: \\0\xe3\x81\x93\xe3\x82\x93\xe3\x81\xab\xe3\x81\xa1\xe3\x81\xaf\\e\r\n",
            FakeSSTP.messages[0],
        )

    def test_sstp_input_decodes_charset_and_rejects_invalid_requests(self):
        root = Path(self.directory.name) / "sstp"
        (root / "api").mkdir(parents=True)
        server = SimpleNamespace(
            file_root=root, file_lock=threading.Lock(), input_timeout=2,
            use_target=True, use_hub=False, hub_url="http://127.0.0.1:1",
        )
        input_server, thread = sstp.start_sstp_input(server, "127.0.0.1", 0)
        self.addCleanup(thread.join)
        self.addCleanup(input_server.server_close)
        self.addCleanup(input_server.shutdown)

        with socket.create_connection(input_server.server_address, timeout=2) as conn:
            request = (
                b"SEND SSTP/1.1\r\nScript: "
                + r"\0こんにちは\e".encode("shift_jis")
                + b"\r\nCharset: Shift_JIS\r\n\r\n"
            )
            conn.sendall(request)
            response = conn.recv(4096)
        self.assertTrue(response.startswith(b"SSTP/1.1 200 OK\r\n"))
        queued = json.loads((root / "api" / "send.txt").read_text())
        self.assertEqual(queued["script"], r"\0こんにちは\e")

        with socket.create_connection(input_server.server_address, timeout=2) as conn:
            conn.sendall(b"SEND SSTP/1.1\r\nCharset: UTF-8\r\n\r\n")
            response = conn.recv(4096)
        self.assertTrue(response.startswith(b"SSTP/1.1 400 Bad Request\r\n"))

    def test_sstp_shutdown_steps_continue_after_keyboard_interrupt(self):
        calls = []

        def flaky_shutdown():
            calls.append("called")
            if len(calls) == 1:
                raise KeyboardInterrupt

        sstp._finish_shutdown(flaky_shutdown)
        self.assertEqual(calls, ["called", "called"])

        class FakeThread:
            def __init__(self):
                self.joins = 0

            def is_alive(self):
                return self.joins < 2

            def join(self, timeout=None):
                self.joins += 1
                if self.joins == 1:
                    raise KeyboardInterrupt

        thread = FakeThread()
        sstp._join_during_shutdown(thread, "Queue worker")
        self.assertEqual(thread.joins, 2)

    def test_sstp_input_rejects_raw_request_over_limit_and_accepts_at_limit(self):
        root = Path(self.directory.name) / "sstp-raw-limit"
        (root / "api").mkdir(parents=True)
        server = SimpleNamespace(
            file_root=root, file_lock=threading.Lock(), input_timeout=2,
            use_target=True, use_hub=False, hub_url="http://127.0.0.1:1",
        )
        input_server, thread = sstp.start_sstp_input(server, "127.0.0.1", 0)
        self.addCleanup(thread.join)
        self.addCleanup(input_server.server_close)
        self.addCleanup(input_server.shutdown)

        def build(total):
            prefix = b"SEND SSTP/1.4\r\nScript: "
            suffix = b"\r\nCharset: UTF-8\r\n\r\n"
            script = b"a" * (total - len(prefix) - len(suffix))
            return prefix + script + suffix, script.decode()

        def send(request):
            with socket.create_connection(input_server.server_address, timeout=2) as conn:
                conn.sendall(request)
                response = b""
                while True:
                    part = conn.recv(4096)
                    if not part:
                        break
                    response += part
            return response

        over_request, _ = build(sstp.MAX_BODY + 100)
        self.assertEqual(len(over_request), sstp.MAX_BODY + 100)
        response = send(over_request)
        self.assertTrue(response.startswith(b"SSTP/1.1 400 Bad Request\r\n"))
        self.assertFalse((root / "api" / "send.txt").exists())

        at_request, expected_script = build(sstp.MAX_BODY)
        self.assertEqual(len(at_request), sstp.MAX_BODY)
        response = send(at_request)
        self.assertTrue(response.startswith(b"SSTP/1.1 200 OK\r\n"))
        queued = json.loads((root / "api" / "send.txt").read_text())
        self.assertEqual(queued["script"], expected_script)

    def test_sstp_input_to_hub_queues_event_with_decoded_sender(self):
        root = Path(self.directory.name) / "sstp-hub-input"
        (root / "api").mkdir(parents=True)
        server = SimpleNamespace(
            file_root=root, file_lock=threading.Lock(), input_timeout=2,
            use_target=True, use_hub=True, hub_url="http://127.0.0.1:1",
        )
        input_server, thread = sstp.start_sstp_input(server, "127.0.0.1", 0)
        self.addCleanup(thread.join)
        self.addCleanup(input_server.server_close)
        self.addCleanup(input_server.shutdown)
        with socket.create_connection(input_server.server_address, timeout=2) as conn:
            request = (
                b"SEND SSTP/1.1\r\nSender: "
                + "名前".encode("shift_jis")
                + b"\r\nScript: "
                + r"\0こんにちは\e".encode("shift_jis")
                + b"\r\nCharset: Shift_JIS\r\n\r\n"
            )
            conn.sendall(request)
            response = conn.recv(4096)
        self.assertTrue(response.startswith(b"SSTP/1.1 200 OK\r\n"))
        queued = json.loads((root / "api" / "events.txt").read_text())
        self.assertEqual(queued, {"sender": "名前", "script": r"\0こんにちは\e"})
        self.assertFalse((root / "api" / "send.txt").exists())

    def test_parse_sstp_request_returns_sender(self):
        script, sender = sstp.parse_sstp_request(
            b"SEND SSTP/1.1\r\nSender: outside\r\n"
            b"Script: \\0hi\\e\r\nCharset: UTF-8\r\n\r\n")
        self.assertEqual((script, sender), (r"\0hi\e", "outside"))
        script, sender = sstp.parse_sstp_request(
            b"SEND SSTP/1.1\r\nScript: \\0hi\\e\r\n\r\n")
        self.assertEqual((script, sender), (r"\0hi\e", ""))

    def test_parse_sstp_request_accepts_missing_final_blank_line(self):
        base = (
            b"SEND SSTP/1.4\r\nSender: outside\r\n"
            b"Script: \\0hi\\e\r\nCharset: UTF-8"
        )
        for ending in (b"\r\n", b"", b"\r\n\r\n\x00", b"\r\n\x00", b"\x00"):
            script, sender = sstp.parse_sstp_request(base + ending)
            self.assertEqual((script, sender), (r"\0hi\e", "outside"))

    def test_parse_sstp_request_accepts_1_4_and_mixed_line_endings(self):
        headers = [
            "Charset: UTF-8",
            "Sender: SakuraTagEditor",
            r"Script: \h\s[0]こんにちは！\_w[500]\u\s[10]今日もいい天気ですね。\n\h\s[5]テスト送信です。\e",
        ]
        script_text = headers[2][len("Script: "):]

        def joined(first_line, ending, prefix=b""):
            lines = [first_line] + headers
            return prefix + (ending.join(lines) + ending + ending).encode()

        cases = [
            joined("SEND SSTP/1.4", "\r\n"),
            joined("SEND SSTP/1.4", "\n"),
            joined("SEND  SSTP/1.4 ", "\r\n"),
            joined("NOTIFY SSTP/1.4", "\r\n"),
            joined("SEND SSTP/1.4", "\r\n", b"\r\n"),
            joined("SEND SSTP/1.4", "\r\n", b"\xef\xbb\xbf"),
            ("SEND SSTP/1.4\n" + "\r\n".join(headers) + "\r\n\r\n").encode(),
        ]
        for request in cases:
            script, sender = sstp.parse_sstp_request(request)
            self.assertEqual((script, sender), (script_text, "SakuraTagEditor"))
        with self.assertRaisesRegex(
                ValueError, r"expected SEND SSTP request: 'FOO SSTP/1\.4'"):
            sstp.parse_sstp_request(joined("FOO SSTP/1.4", "\r\n"))
        with self.assertRaisesRegex(
                ValueError, r"expected SEND SSTP request: 'SEND SSTP/2\.0'"):
            sstp.parse_sstp_request(joined("SEND SSTP/2.0", "\r\n"))

    def test_sstp_input_accepts_lf_only_request(self):
        root = Path(self.directory.name) / "sstp-lf-input"
        (root / "api").mkdir(parents=True)
        server = SimpleNamespace(
            file_root=root, file_lock=threading.Lock(), input_timeout=2,
            use_target=True, use_hub=False, hub_url="http://127.0.0.1:1",
        )
        input_server, thread = sstp.start_sstp_input(server, "127.0.0.1", 0)
        self.addCleanup(thread.join)
        self.addCleanup(input_server.server_close)
        self.addCleanup(input_server.shutdown)
        with socket.create_connection(input_server.server_address, timeout=2) as conn:
            conn.sendall(
                b"SEND SSTP/1.4\nSender: SakuraTagEditor\n"
                b"Script: \\0hi\\e\nCharset: UTF-8\n\n")
            response = conn.recv(4096)
        self.assertTrue(response.startswith(b"SSTP/1.1 200 OK\r\n"))
        queued = json.loads((root / "api" / "send.txt").read_text())
        self.assertEqual(queued["script"], r"\0hi\e")

    def test_sstp_over_http_body_unwraps_and_validates(self):
        body = (
            b"SEND SSTP/1.4\r\nSender: outside\r\n"
            b"Script: \\0hi\\e\r\nCharset: UTF-8\r\n\r\n"
        )

        def wrapped(method="POST", path="/api/sstp/v1", length=None, payload=body):
            if length is None:
                length = len(payload)
            return (
                f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:9801\r\n"
                f"Content-Type: text/plain\r\nContent-Length: {length}\r\n\r\n"
            ).encode() + payload

        self.assertEqual(sstp.sstp_over_http_body(wrapped()), body)
        self.assertEqual(
            sstp.parse_sstp_request(sstp.sstp_over_http_body(wrapped())),
            (r"\0hi\e", "outside"),
        )
        self.assertIsNone(sstp.sstp_over_http_body(body))
        with self.assertRaisesRegex(sstp.HttpFramingError, "missing Content-Length"):
            sstp.sstp_over_http_body(
                b"POST /api/sstp/v1 HTTP/1.1\r\nHost: 127.0.0.1:9801\r\n\r\n" + body)
        with self.assertRaises(sstp.HttpFramingError) as error:
            sstp.sstp_over_http_body(wrapped(path="/v1/send"))
        self.assertEqual(error.exception.status, 404)
        with self.assertRaises(sstp.HttpFramingError) as error:
            sstp.sstp_over_http_body(wrapped(method="GET"))
        self.assertEqual(error.exception.status, 405)
        with self.assertRaisesRegex(ValueError, "incomplete SSTP over HTTP"):
            sstp.sstp_over_http_body(wrapped()[:-1])

    def test_sstp_input_accepts_sstp_over_http_post_split_in_writes(self):
        root = Path(self.directory.name) / "sstp-http-input"
        (root / "api").mkdir(parents=True)
        server = SimpleNamespace(
            file_root=root, file_lock=threading.Lock(), input_timeout=2,
            use_target=True, use_hub=False, hub_url="http://127.0.0.1:1",
        )
        input_server, thread = sstp.start_sstp_input(server, "127.0.0.1", 0)
        self.addCleanup(thread.join)
        self.addCleanup(input_server.server_close)
        self.addCleanup(input_server.shutdown)
        body = (
            b"SEND SSTP/1.4\r\nSender: SakuraTagEditor\r\n"
            b"Script: \\0hi\\e\r\nCharset: UTF-8\r\n\r\n"
        )
        head = (
            b"POST /api/sstp/v1 HTTP/1.1\r\nHost: 127.0.0.1:9801\r\n"
            b"Content-Type: text/plain\r\nContent-Length: "
            + str(len(body)).encode() + b"\r\n\r\n"
        )
        with socket.create_connection(input_server.server_address, timeout=2) as conn:
            conn.sendall(head)
            conn.sendall(body)
            response = b""
            while True:
                part = conn.recv(4096)
                if not part:
                    break
                response += part
        self.assertTrue(response.startswith(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: "))
        self.assertIn(b"\r\n\r\nSSTP/1.1 200 OK\r\nCharset: UTF-8\r\n\r\n", response)
        queued = json.loads((root / "api" / "send.txt").read_text())
        self.assertEqual(queued["script"], r"\0hi\e")

    def test_sstp_input_over_http_accepts_body_without_final_blank_line(self):
        root = Path(self.directory.name) / "sstp-http-no-final-blank"
        (root / "api").mkdir(parents=True)
        server = SimpleNamespace(
            file_root=root, file_lock=threading.Lock(), input_timeout=2,
            use_target=True, use_hub=False, hub_url="http://127.0.0.1:1",
        )
        input_server, thread = sstp.start_sstp_input(server, "127.0.0.1", 0)
        self.addCleanup(thread.join)
        self.addCleanup(input_server.server_close)
        self.addCleanup(input_server.shutdown)
        bodies = [
            b"SEND SSTP/1.4\r\nSender: SakuraTagEditor\r\n"
            b"Script: \\0hi\\e\r\nCharset: UTF-8\r\n",
            b"SEND SSTP/1.4\r\nSender: SakuraTagEditor\r\n"
            b"Script: \\0hi\\e\r\nCharset: UTF-8\r\n\r\n\x00",
        ]
        for body in bodies:
            conn = http.client.HTTPConnection(
                *input_server.server_address, timeout=2)
            self.addCleanup(conn.close)
            conn.request("POST", "/api/sstp/v1", body=body,
                         headers={"Content-Type": "text/plain"})
            response = conn.getresponse()
            payload = response.read()
            self.assertEqual(response.status, 200)
            self.assertTrue(payload.startswith(b"SSTP/1.1 200 OK\r\n"))
            conn.close()
            queued = [
                json.loads(line)
                for line in (root / "api" / "send.txt").read_text().splitlines()
                if line
            ]
            self.assertEqual(queued[-1]["script"], r"\0hi\e")

    def test_sstp_input_over_http_sstp_error_still_returns_http_200(self):
        root = Path(self.directory.name) / "sstp-http-error"
        (root / "api").mkdir(parents=True)
        server = SimpleNamespace(
            file_root=root, file_lock=threading.Lock(), input_timeout=2,
            use_target=True, use_hub=False, hub_url="http://127.0.0.1:1",
        )
        input_server, thread = sstp.start_sstp_input(server, "127.0.0.1", 0)
        self.addCleanup(thread.join)
        self.addCleanup(input_server.server_close)
        self.addCleanup(input_server.shutdown)
        body = b"SEND SSTP/1.4\r\nCharset: UTF-8\r\n\r\n"
        conn = http.client.HTTPConnection(
            *input_server.server_address, timeout=2)
        self.addCleanup(conn.close)
        conn.request("POST", "/api/sstp/v1", body=body,
                     headers={"Content-Type": "text/plain"})
        response = conn.getresponse()
        payload = response.read()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "text/plain")
        self.assertTrue(payload.startswith(b"SSTP/1.1 400 Bad Request\r\n"))
        self.assertFalse((root / "api" / "send.txt").exists())

    def test_sstp_input_over_http_framing_errors_return_http_status(self):
        root = Path(self.directory.name) / "sstp-http-framing"
        (root / "api").mkdir(parents=True)
        server = SimpleNamespace(
            file_root=root, file_lock=threading.Lock(), input_timeout=2,
            use_target=True, use_hub=False, hub_url="http://127.0.0.1:1",
        )
        input_server, thread = sstp.start_sstp_input(server, "127.0.0.1", 0)
        self.addCleanup(thread.join)
        self.addCleanup(input_server.server_close)
        self.addCleanup(input_server.shutdown)

        def send(request):
            with socket.create_connection(input_server.server_address, timeout=2) as conn:
                conn.sendall(request)
                response = b""
                while True:
                    part = conn.recv(4096)
                    if not part:
                        break
                    response += part
            return response

        body = b"SEND SSTP/1.4\r\nScript: \\0hi\\e\r\n\r\n"
        missing_length = send(
            b"POST /api/sstp/v1 HTTP/1.1\r\nHost: 127.0.0.1:9801\r\n\r\n" + body)
        self.assertTrue(missing_length.startswith(b"HTTP/1.1 400 Bad Request\r\n"))
        wrong_path = send(
            b"POST /v1/send HTTP/1.1\r\nHost: 127.0.0.1:9801\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
        self.assertTrue(wrong_path.startswith(b"HTTP/1.1 404 Not Found\r\n"))
        self.assertFalse((root / "api" / "send.txt").exists())

    def test_sstp_input_rejects_port_already_in_use(self):
        occupied = socketserver.TCPServer(("127.0.0.1", 0), socketserver.BaseRequestHandler)
        self.addCleanup(occupied.server_close)
        server = SimpleNamespace()
        with self.assertRaises(OSError):
            sstp.start_sstp_input(server, *occupied.server_address)

    def test_plain_irc_file_queues_lines_with_interval(self):
        root = Path(self.directory.name)
        (root / "api" / "text.d").mkdir(parents=True)
        server = SimpleNamespace(file_root=root, file_lock=threading.Lock(),
                                 bot=SimpleNamespace(args=SimpleNamespace(
                                     channel=["#one", "#two"], interval=0.3)))
        path = root / "api" / "text.d" / "0001.txt"
        path.write_text("hello\n\nworld\n", encoding="utf-8")
        stop, thread = web_api.start_text_worker(
            server, lambda file, stop: irc.process_text(server, file, stop), irc.LOG
        )
        self.addCleanup(thread.join)
        self.addCleanup(stop.set)
        queue = root / "api" / "command.txt"
        deadline = time.monotonic() + 3
        while not queue.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(path.exists())
        self.assertEqual(len(queue.read_text().splitlines()), 1)
        while path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(path.exists())
        self.assertEqual([json.loads(line)["line"] for line in queue.read_text().splitlines()],
                         ["PRIVMSG #one :hello", "PRIVMSG #one :world"])

    def test_changed_plain_file_is_retained_until_changed_again(self):
        root = Path(self.directory.name)
        (root / "api" / "text.d").mkdir(parents=True)
        server = SimpleNamespace(file_root=root, file_lock=threading.Lock())
        path = root / "api" / "text.d" / "0001.txt"
        path.write_text("old", encoding="utf-8")
        started, resume = threading.Event(), threading.Event()

        def process(file, stop):
            file.read()
            started.set()
            resume.wait(2)
            return True

        with self.assertLogs("file-test", level="ERROR") as logs:
            stop, thread = web_api.start_text_worker(server, process, logging.getLogger("file-test"))
            self.assertTrue(started.wait(2))
            path.write_text("new content", encoding="utf-8")
            resume.set()
            time.sleep(0.35)
            stop.set()
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(path.read_text(), "new content")
        self.assertIn("changed during processing", logs.output[0])

    def serve(self, server):
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def test_hub_to_sstp_end_to_end_and_invalid_input(self):
        FakeSSTP.messages = []
        ghost = self.serve(socketserver.TCPServer(("127.0.0.1", 0), FakeSSTP))
        sstp_server = ThreadingHTTPServer(("127.0.0.1", 0), sstp.Handler)
        sstp_server.target_host = "127.0.0.1"
        sstp_server.target_port = ghost.server_address[1]
        sstp_server.sender = "test"
        sstp_server.charset = "UTF-8"
        sstp_server.timeout = 2
        self.queues(sstp_server, sstp)
        self.serve(sstp_server)
        hub_server = ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler)
        hub_server.sstp_url = f"http://127.0.0.1:{sstp_server.server_address[1]}"
        hub_server.timeout = 3
        hub_server.forward_private = False
        self.queues(hub_server, hub)
        self.serve(hub_server)
        url = f"http://127.0.0.1:{hub_server.server_address[1]}"
        status, response = post(url + "/v1/events/irc", {
            "nickname": "alice", "target": "#test", "text": r"hello \e%",
            "private": False,
        })
        self.assertEqual(status, 202)
        self.assertEqual(response["status"], "queued")
        self.wait_messages(1)
        self.assertIn(b"Script: \\1[#test] alice: hello \\\\e\\%\\e\r\n", FakeSSTP.messages[0])
        status, response = post(url + "/v1/events/irc", {
            "nickname": "alice", "target": "bot", "text": "secret", "private": True,
        })
        self.assertEqual(response["status"], "queued")
        time.sleep(0.4)
        self.assertEqual(len(FakeSSTP.messages), 1)
        hub_server.forward_private = True
        status, response = post(url + "/v1/events/irc", {
            "nickname": "alice", "target": "bot", "text": r"private \e%",
            "private": True,
        })
        self.assertEqual(status, 202)
        self.assertEqual(response["status"], "queued")
        self.wait_messages(2)
        self.assertIn(b"Script: \\1[DM] alice: private \\\\e\\%\\e\r\n", FakeSSTP.messages[1])
        status, response = post(url + "/v1/events/irc", {
            "nickname": "bot", "target": "#test", "text": r"own \e%",
            "private": False, "own": True,
        })
        self.assertEqual(status, 202)
        self.wait_messages(3)
        self.assertIn(b"Script: \\0own \\\\e\\%\\e\r\n", FakeSSTP.messages[2])
        with self.assertRaises(HTTPError) as error:
            post(url + "/v1/send", {"text": ""})
        self.assertEqual(error.exception.code, 400)
        error.exception.close()

    def test_sstp_event_plain_lines_split_and_validation(self):
        self.assertEqual(hub.plain_irc_lines("", r"\0hello\n\n\1world\e"),
                         ["SSTP 0> hello", "SSTP 1> world"])
        self.assertEqual(hub.plain_irc_lines("alice", r"\h[10]style\e"),
                         ["alice 10> style"])
        self.assertEqual(hub.plain_irc_lines("alice", r"\s[10]\e"), [])
        self.assertEqual(hub.irc_lines("alice", r"\0hello\n\1world\e", "raw"),
                         [r"\0hello\n\1world\e"])
        self.assertEqual(hub.irc_lines("alice", r"\0hello\e"), ["alice 0> hello"])
        with self.assertRaises(ValueError):
            hub.irc_lines("alice", r"\0hello\e", "bogus")
        chunks = hub.split_irc_text("あ" * 200, "#x")
        self.assertEqual("".join(chunks), "あ" * 200)
        self.assertTrue(all(hub.irc_frame_size("#x", chunk) <= 512 for chunk in chunks))
        for bad in ({"sender": "a", "script": ""},
                    {"sender": "a", "script": "a\nb"},
                    {"sender": "a\x01", "script": r"\0hi\e"},
                    {"sender": "a", "script": r"\0hi\e", "extra": 1}):
            with self.assertRaises(ValueError):
                hub.validate_sstp_event(bad)

    def test_hub_sstp_event_delivers_to_all_outputs_and_irc_event_skips_irc(self):
        recorded = []

        class Recorder(BaseHTTPRequestHandler):
            def do_POST(self):
                size = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(size))
                recorded.append((self.path, body))
                data = b"{}"
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, fmt, *args):
                pass

        recorder = ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
        self.serve(recorder)
        base = f"http://127.0.0.1:{recorder.server_address[1]}"
        hub_server = ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler)
        hub_server.sstp_url = base
        hub_server.voice_url = base
        hub_server.irc_url = base
        hub_server.irc_target = "#test"
        hub_server.timeout = 3
        hub_server.forward_private = True
        hub_server.use_sstp = True
        hub_server.use_voice = True
        hub_server.use_irc = True
        hub_server.irc_mode = "plain"
        hub_server.irc_interval = 0
        hub_server.voice_scope_0, hub_server.voice_scope_1 = 108, 3
        self.queues(hub_server, hub)
        self.serve(hub_server)
        url = f"http://127.0.0.1:{hub_server.server_address[1]}"

        def wait_for(count):
            deadline = time.monotonic() + 5
            while len(recorded) < count and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertGreaterEqual(len(recorded), count)

        status, response = post(url + "/v1/events/sstp",
                                {"sender": "alice", "script": r"\0hello\n\1world\0\e"})
        self.assertEqual((status, response), (202, {"status": "queued"}))
        wait_for(4)
        self.assertEqual(recorded[0], ("/v1/send", {"script": r"\0hello\n\1world\0\e"}))
        self.assertEqual(recorded[1], ("/v1/send", {"text": "hello\n", "model_id": 108}))
        self.assertEqual(recorded[2], ("/v1/send", {"text": "world", "model_id": 3}))
        self.assertEqual(recorded[3], ("/v1/send", {"target": "#test",
                                                    "text": "alice 0> hello"}))
        # The world line follows as the next IRC delivery.
        wait_for(5)
        self.assertEqual(recorded[4], ("/v1/send", {"target": "#test",
                                                    "text": "alice 1> world"}))

        # IRC-origin events go to SSTP and VOICE, never back to IRC.
        before = len(recorded)
        status, _ = post(url + "/v1/events/irc",
                         {"nickname": "bob", "target": "#test", "text": "hi",
                          "private": False})
        self.assertEqual(status, 202)
        wait_for(before + 2)
        new = recorded[before:]
        self.assertEqual(len(new), 2)
        self.assertNotIn("#test", [body.get("target") for _path, body in new])

        # Simple text goes to SSTP and VOICE through HUB, never to IRC.
        before = len(recorded)
        status, _ = post(url + "/v1/send", {"text": "plain hello"})
        self.assertEqual(status, 202)
        wait_for(before + 2)
        self.assertEqual(recorded[before:before + 2], [
            ("/v1/send", {"script": r"\0plain hello\e"}),
            ("/v1/send", {"text": "plain hello", "model_id": 108}),
        ])

        # Voice-only simple text is still accepted.
        hub_server.use_sstp = False
        before = len(recorded)
        status, _ = post(url + "/v1/send", {"text": "voice only"})
        self.assertEqual(status, 202)
        wait_for(before + 1)
        self.assertEqual(recorded[before:before + 1],
                         [("/v1/send", {"text": "voice only", "model_id": 108})])
        hub_server.use_sstp = True

        # Invalid SSTP events are rejected at the door.
        for bad in ({"sender": "a", "script": ""},
                    {"sender": "a", "script": r"\0hi\e", "extra": 1}):
            with self.assertRaises(HTTPError) as error:
                post(url + "/v1/events/sstp", bad)
            self.assertEqual(error.exception.code, 400)
            error.exception.close()

        # With IRC output disabled, SSTP events no longer reach IRC.
        hub_server.use_irc = False
        before = len(recorded)
        post(url + "/v1/events/sstp", {"sender": "alice", "script": r"\0again\e"})
        wait_for(before + 2)
        self.assertEqual(len(recorded), before + 2)

    def test_hub_irc_raw_mode_and_interval(self):
        sent = []

        def fake_post(url, body, timeout):
            sent.append((time.monotonic(), body))
            return {}

        server = SimpleNamespace(
            use_irc=True, irc_url="http://127.0.0.1:1", irc_target="#test",
            timeout=3, irc_mode="raw", irc_interval=0, _irc_last_sent=None)
        with patch.object(hub, "post_json", fake_post):
            hub.deliver_irc(server, "alice", r"\0hello\n\1world\e")
        self.assertEqual([body for _stamp, body in sent],
                         [{"target": "#test", "text": r"\0hello\n\1world\e"}])

        sent.clear()
        server.irc_mode = "plain"
        server.irc_interval = 0.25
        server._irc_last_sent = None
        with patch.object(hub, "post_json", fake_post):
            hub.deliver_irc(server, "alice", r"\0hello\1world\e")
            hub.deliver_irc(server, "alice", r"\0again\e")
        self.assertEqual([body["text"] for _stamp, body in sent],
                         ["alice 0> hello", "alice 1> world", "alice 0> again"])
        self.assertGreaterEqual(sent[1][0] - sent[0][0], 0.2)
        self.assertGreaterEqual(sent[2][0] - sent[1][0], 0.2)

    def test_health_counts_keep_failure_after_later_success(self):
        server = SimpleNamespace()
        web_api.note_health(server, False, RuntimeError("boom"))
        web_api.note_health(server, True)
        web_api.note_health(server, True)
        tail = web_api.health_tail(server)
        self.assertEqual(tail["success_count"], 2)
        self.assertEqual(tail["failure_count"], 1)
        self.assertEqual(tail["last_failure"], "boom")
        self.assertIsNotNone(tail["last_success_at"])
        self.assertIsNotNone(tail["last_failure_at"])

    def test_hub_irc_delivery_preparation_failure_does_not_raise(self):
        sent = []

        def fake_post(url, body, timeout):
            sent.append(body)
            return {}

        server = SimpleNamespace(
            use_irc=True, irc_url="http://127.0.0.1:1",
            timeout=3, irc_mode="plain", irc_interval=0, _irc_last_sent=None)
        with patch.object(hub, "post_json", fake_post):
            hub.deliver_irc(server, "alice", r"\0hello\1world\e")
        self.assertEqual(sent, [])
        self.assertEqual(web_api.health_tail(server)["failure_count"], 2)

    def test_sstp_plain_file_to_hub_queues_event(self):
        root = Path(self.directory.name) / "sstp-plain-hub"
        (root / "api").mkdir(parents=True)
        server = SimpleNamespace(
            file_root=root, file_lock=threading.Lock(),
            use_hub=True, use_target=True, hub_url="http://127.0.0.1:1")
        self.assertTrue(sstp.process_text(server, io.StringIO("hello\\world%\nnext"), None))
        queued = json.loads((root / "api" / "events.txt").read_text())
        self.assertEqual(queued, {"sender": "", "script": r"\0hello\\world\%\nnext\e"})
        self.assertFalse((root / "api" / "send.txt").exists())

    def test_send_sstp_accepts_response_1_4(self):
        ghost = self.serve(socketserver.TCPServer(("127.0.0.1", 0), FakeSSTP14))
        code, status = sstp.send_sstp(
            "127.0.0.1", ghost.server_address[1], "test", "UTF-8", 2, r"\0hi\e")
        self.assertEqual((code, status), (200, "SSTP/1.4 200 OK"))

    def test_sstp_rejects_header_injection(self):
        with self.assertRaises(ValueError):
            sstp.send_sstp("127.0.0.1", 9801, "test", "UTF-8", 1, "bad\r\nX: injected")

    def test_sstp_failures_name_target_and_phase(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        with self.assertRaisesRegex(web_api.PeerError, f"SSTP 127.0.0.1:{port}: connect failed"):
            sstp.send_sstp("127.0.0.1", port, "test", "UTF-8", 1, "\\0hi\\e")
        silent = self.serve(socketserver.TCPServer(("127.0.0.1", 0), SilentSSTP))
        port = silent.server_address[1]
        with self.assertRaisesRegex(web_api.PeerError, f"SSTP 127.0.0.1:{port}: no response: timed out"):
            sstp.send_sstp("127.0.0.1", port, "test", "UTF-8", 0.3, "\\0hi\\e")

    def test_log_levels_merge_defaults_config_and_cli(self):
        parser = argparse.ArgumentParser()
        web_api.add_log_argument(parser)
        args = parser.parse_args(["--log", "client=error", "--log", "system=all"])
        levels = web_api.resolve_log(parser, args, {"log": {"server": "none", "client": "info"}})
        self.assertEqual(levels, {"server": "none", "client": "error", "system": "all"})
        for bad in (["--log", "bogus=info"], ["--log", "client=worn"], ["--log", "client"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                web_api.resolve_log(parser, parser.parse_args(bad), {})

    def test_setup_logging_writes_each_channel_to_its_file(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(web_api, "ROOT", Path(directory)):
            web_api.setup_logging("svc", {"server": "none", "client": "none", "system": "none"})
            for channel in web_api.CHANNELS:
                logging.getLogger(f"svc.{channel}").info("hello %s", channel)
            for handler in [h for c in web_api.CHANNELS for h in logging.getLogger(f"svc.{c}").handlers]:
                handler.flush()
            for channel in web_api.CHANNELS:
                self.assertIn(
                    f"hello {channel}",
                    (Path(directory) / "services/svc/log" / f"{channel}.log").read_text(),
                )
                logger = logging.getLogger(f"svc.{channel}")
                for handler in list(logger.handlers):
                    logger.removeHandler(handler)
                    handler.close()

    def test_setup_logging_rotates_channel_logs_by_size(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(web_api, "ROOT", Path(directory)), \
             patch.object(web_api, "LOG_MAX_BYTES", 200):
            web_api.setup_logging("svcrot", {"server": "none", "client": "none",
                                             "system": "none"})
            try:
                logger = logging.getLogger("svcrot.system")
                for index in range(20):
                    logger.info("rotation probe line %02d %s", index, "x" * 40)
                for handler in logger.handlers:
                    handler.flush()
                log = Path(directory) / "services/svcrot/log/system.log"
                rotated = Path(str(log) + ".1")
                self.assertTrue(rotated.is_file())
                self.assertGreater(rotated.stat().st_size, 0)
                self.assertTrue(log.is_file())
                self.assertLessEqual(log.stat().st_size, 200)
            finally:
                for channel in web_api.CHANNELS:
                    channel_logger = logging.getLogger(f"svcrot.{channel}")
                    for handler in list(channel_logger.handlers):
                        channel_logger.removeHandler(handler)
                        handler.close()

    def test_web_ui_log_uses_reachable_host_and_actual_port(self):
        logger = logging.getLogger("web-ui-test")
        for address, url in (
            (("0.0.0.0", 9123), "http://localhost:9123/"),
            (("127.0.0.1", 9124), "http://localhost:9124/"),
            (("192.0.2.10", 9125), "http://192.0.2.10:9125/"),
        ):
            with self.subTest(address=address), self.assertLogs(logger, level="INFO") as logs:
                web_api.log_web_ui(logger, SimpleNamespace(server_address=address))
            messages = [record.getMessage() for record in logs.records]
            self.assertEqual(messages[-1], f"Web UI: {url}")
            warnings = [record for record in logs.records if record.levelname == "WARNING"]
            if address[0] == "127.0.0.1":
                self.assertEqual(warnings, [])
            else:
                self.assertEqual(len(warnings), 1)
                self.assertIn("no authentication", warnings[0].getMessage())

    def test_report_level_comes_from_error(self):
        log = logging.getLogger("report-test")
        with self.assertLogs(log, "WARNING") as logs:
            web_api.report(log, web_api.PeerError("X", "h:1", "no response"), "ctx")
            web_api.report(log, OSError("disk"), "ctx")
        self.assertEqual([r.levelname for r in logs.records], ["WARNING", "ERROR"])

    def test_hub_without_sstp_logs_delivery_error(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        server = ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler)
        server.sstp_url = f"http://127.0.0.1:{port}"
        server.timeout = 1
        server.forward_private = False
        self.queues(server, hub)
        self.serve(server)
        with self.assertLogs("hub", level="WARNING") as logs:
            status, response = post(f"http://127.0.0.1:{server.server_address[1]}/v1/send", {"text": "hello"})
            self.assertEqual((status, response), (202, {"status": "queued"}))
            time.sleep(0.5)
        self.assertIn("Delivery failed; message not retried", logs.output[0])
        self.assertIn(f"SSTP service 127.0.0.1:{port}:", logs.output[0])

    def test_hub_post_oserror_before_body_is_read_still_replies_500(self):
        class BadReader:
            def read(self, size):
                raise OSError("read failed")

        for path, queue in (("/v1/send", "send.txt"),
                            ("/v1/events/irc", "events.txt")):
            with self.subTest(path=path):
                handler = hub.Handler.__new__(hub.Handler)
                handler.path = path
                handler.headers = {"Content-Length": "2"}
                handler.server = SimpleNamespace(use_sstp=True)
                handler.rfile = BadReader()
                replies = []
                handler.reply = lambda status, body: replies.append((status, body))
                with patch.object(hub, "report") as report:
                    handler.do_POST()
                self.assertEqual(replies, [(500, {"error": "could not write queue"})])
                self.assertEqual(report.call_args.args[2],
                                 f"Could not enqueue {queue}")

    def test_disabled_hub_retains_files_and_rejects_api(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler)
        root = Path(self.directory.name) / "hub-disabled"
        (root / "api").mkdir(parents=True)
        server.file_root, server.file_lock = root, threading.Lock()
        server.use_sstp = False
        server.use_voice = False
        server.use_irc = False
        queued = {"send.txt": '{"text":"hello"}\n',
                  "events.txt": '{"nickname":"alice","target":"#a","text":"hi","private":false}\n',
                  "sstp_events.txt": '{"sender":"alice","script":"\\0hi\\e"}\n'}
        for name, contents in queued.items():
            (root / "api" / name).write_text(contents, encoding="utf-8")
        stop, thread = hub.start_queues(server)
        self.addCleanup(thread.join)
        self.addCleanup(stop.set)
        self.serve(server)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        for path, body in (("/v1/send", {"text": "hello"}),
                           ("/v1/events/irc", {"nickname": "alice", "target": "#a",
                                               "text": "hi", "private": False})):
            with self.assertRaises(HTTPError) as error:
                post(base + path, body)
            self.assertEqual(error.exception.code, 503)
            self.assertIn("disabled", error.exception.read().decode())
            error.exception.close()
        time.sleep(0.35)
        for name, contents in queued.items():
            self.assertEqual((root / "api" / name).read_text(encoding="utf-8"), contents)

    def test_sstp_disabled_targets_reject_http_and_sstp_and_retain_queue(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), sstp.Handler)
        root = Path(self.directory.name) / "sstp-disabled"
        (root / "api").mkdir(parents=True)
        server.file_root, server.file_lock = root, threading.Lock()
        server.use_target, server.use_hub, server.input_timeout = False, False, 2
        server.hub_url = "http://127.0.0.1:1"
        queue = root / "api" / "send.txt"
        queue.write_text('{"script":"\\\\0hello\\\\e"}\n', encoding="utf-8")
        stop, thread = sstp.start_queues(server)
        self.addCleanup(thread.join)
        self.addCleanup(stop.set)
        self.serve(server)
        input_server, input_thread = sstp.start_sstp_input(server, "127.0.0.1", 0)
        self.addCleanup(input_thread.join)
        self.addCleanup(input_server.server_close)
        self.addCleanup(input_server.shutdown)
        with self.assertRaises(HTTPError) as error:
            post(f"http://127.0.0.1:{server.server_address[1]}/v1/send", {"script": r"\0hi\e"})
        self.assertEqual(error.exception.code, 503)
        error.exception.close()
        with socket.create_connection(input_server.server_address, timeout=2) as conn:
            conn.sendall(b"SEND SSTP/1.1\r\nScript: \\0hi\\e\r\n\r\n")
            self.assertTrue(conn.recv(4096).startswith(b"SSTP/1.1 503 "))
        time.sleep(0.35)
        self.assertEqual(queue.read_text(encoding="utf-8"), '{"script":"\\\\0hello\\\\e"}\n')

    def test_sstp_events_http_queues_event_or_ghost_only(self):
        def make_server(name, use_hub, use_target):
            root = Path(self.directory.name) / name
            (root / "api").mkdir(parents=True)
            server = ThreadingHTTPServer(("127.0.0.1", 0), sstp.Handler)
            server.file_root = root
            server.file_lock = threading.Lock()
            server.use_hub, server.use_target = use_hub, use_target
            self.serve(server)
            return server, root

        def queued(root, name):
            path = root / "api" / name
            if not path.exists():
                return []
            return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

        server, root = make_server("sstp-events-hub", True, True)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        status, response = post(base + "/v1/events",
                                  {"sender": "alice", "script": r"\0hi\e"})
        self.assertEqual((status, response), (202, {"status": "queued"}))
        self.assertEqual(queued(root, "events.txt"),
                         [{"sender": "alice", "script": r"\0hi\e"}])
        self.assertEqual(queued(root, "send.txt"), [])
        status, _ = post(base + "/v1/events", {"script": r"\0again\e"})
        self.assertEqual(status, 202)
        self.assertEqual(queued(root, "events.txt"), [
            {"sender": "alice", "script": r"\0hi\e"},
            {"sender": "", "script": r"\0again\e"},
        ])
        status, _ = post(base + "/v1/send", {"script": r"\0direct\e"})
        self.assertEqual(status, 202)
        self.assertEqual(queued(root, "send.txt"), [{"script": r"\0direct\e"}])
        for bad in ({"sender": "alice"},
                    {"script": r"\0hi\e", "text": "x"},
                    {"script": r"\0hi\e", "sender": "a\nb"},
                    {"script": ""},
                    {"script": "a\nb"}):
            with self.assertRaises(HTTPError) as error:
                post(base + "/v1/events", bad)
            self.assertEqual(error.exception.code, 400)
            error.exception.close()
        self.assertEqual(len(queued(root, "events.txt")), 2)
        self.assertEqual(queued(root, "send.txt"), [{"script": r"\0direct\e"}])

        server, root = make_server("sstp-events-ghost", False, True)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        status, _ = post(base + "/v1/events",
                           {"sender": "alice", "script": r"\0hi\e"})
        self.assertEqual(status, 202)
        self.assertEqual(queued(root, "send.txt"), [{"script": r"\0hi\e"}])
        self.assertEqual(queued(root, "events.txt"), [])

        server, root = make_server("sstp-events-disabled", False, False)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        for path, body in (("/v1/events", {"script": r"\0hi\e"}),
                           ("/v1/send", {"script": r"\0hi\e"})):
            with self.assertRaises(HTTPError) as error:
                post(base + path, body)
            self.assertEqual(error.exception.code, 503)
            error.exception.close()
        self.assertEqual(list((root / "api").iterdir()), [])

    def test_sstp_events_http_reaches_voice_and_irc_through_hub(self):
        FakeSSTP.messages = []
        recorded = []

        class Recorder(BaseHTTPRequestHandler):
            def do_POST(self):
                size = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(size))
                recorded.append((self.path, body))
                data = b"{}"
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, fmt, *args):
                pass

        recorder = ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
        self.serve(recorder)
        recorder_base = f"http://127.0.0.1:{recorder.server_address[1]}"
        ghost = self.serve(socketserver.TCPServer(("127.0.0.1", 0), FakeSSTP))

        hub_server = ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler)
        hub_server.voice_url = recorder_base
        hub_server.irc_url = recorder_base
        hub_server.irc_target = "#test"
        hub_server.timeout = 3
        hub_server.forward_private = True
        hub_server.use_sstp = True
        hub_server.use_voice = True
        hub_server.use_irc = True
        hub_server.irc_mode = "plain"
        hub_server.irc_interval = 0
        hub_server.voice_scope_0, hub_server.voice_scope_1 = 108, 3
        hub_root = Path(self.directory.name) / "hub-events-e2e"
        (hub_root / "api").mkdir(parents=True)
        hub_server.file_root = hub_root
        hub_server.file_lock = threading.Lock()
        hub_stop, hub_thread = hub.start_queues(hub_server)
        self.addCleanup(hub_thread.join)
        self.addCleanup(hub_stop.set)
        self.serve(hub_server)

        sstp_server = ThreadingHTTPServer(("127.0.0.1", 0), sstp.Handler)
        sstp_server.target_host = "127.0.0.1"
        sstp_server.target_port = ghost.server_address[1]
        sstp_server.sender, sstp_server.charset, sstp_server.timeout = "test", "UTF-8", 3
        sstp_server.use_target = True
        sstp_server.use_hub = True
        sstp_server.hub_url = f"http://127.0.0.1:{hub_server.server_address[1]}"
        hub_server.sstp_url = f"http://127.0.0.1:{sstp_server.server_address[1]}"
        sstp_root = Path(self.directory.name) / "sstp-events-e2e"
        (sstp_root / "api").mkdir(parents=True)
        sstp_server.file_root = sstp_root
        sstp_server.file_lock = threading.Lock()
        sstp_stop, sstp_thread = sstp.start_queues(sstp_server)
        self.addCleanup(sstp_thread.join)
        self.addCleanup(sstp_stop.set)
        self.serve(sstp_server)

        sstp_base = f"http://127.0.0.1:{sstp_server.server_address[1]}"
        status, response = post(sstp_base + "/v1/events",
                                  {"sender": "alice", "script": r"\0hello\e"})
        self.assertEqual((status, response), (202, {"status": "queued"}))
        self.wait_messages(1)
        self.assertIn(b"Script: \\0hello\\e\r\n", FakeSSTP.messages[0])
        deadline = time.monotonic() + 5
        while len(recorded) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(recorded, [
            ("/v1/send", {"text": "hello", "model_id": 108}),
            ("/v1/send", {"target": "#test", "text": "alice 0> hello"}),
        ])

        status, _ = post(sstp_base + "/v1/send", {"script": r"\0direct\e"})
        self.assertEqual(status, 202)
        self.wait_messages(2)
        self.assertIn(b"Script: \\0direct\\e\r\n", FakeSSTP.messages[1])
        time.sleep(0.5)
        self.assertEqual(len(recorded), 2)

    def test_direct_and_http_queue_inputs_match_and_partial_line_waits(self):
        FakeSSTP.messages = []
        ghost = self.serve(socketserver.TCPServer(("127.0.0.1", 0), FakeSSTP))
        server = ThreadingHTTPServer(("127.0.0.1", 0), sstp.Handler)
        server.target_host = "127.0.0.1"
        server.target_port = ghost.server_address[1]
        server.sender, server.charset, server.timeout = "test", "UTF-8", 2
        self.queues(server, sstp)
        self.serve(server)
        queue = server.file_root / "api" / "send.txt"
        with queue.open("ab") as file:
            file.write(b'{"script":"\\\\0hello\\\\e"}')
        time.sleep(0.4)
        self.assertEqual(FakeSSTP.messages, [])
        with queue.open("ab") as file:
            file.write(b"\n")
        self.wait_messages(1)
        status, _ = post(f"http://127.0.0.1:{server.server_address[1]}/v1/send",
                         {"script": r"\0hello\e"})
        self.assertEqual(status, 202)
        self.wait_messages(2)
        self.assertEqual(FakeSSTP.messages[0], FakeSSTP.messages[1])

    def test_hub_file_and_http_send_use_same_path(self):
        FakeSSTP.messages = []
        ghost = self.serve(socketserver.TCPServer(("127.0.0.1", 0), FakeSSTP))
        sstp_server = ThreadingHTTPServer(("127.0.0.1", 0), sstp.Handler)
        sstp_server.target_host, sstp_server.target_port = "127.0.0.1", ghost.server_address[1]
        sstp_server.sender, sstp_server.charset, sstp_server.timeout = "test", "UTF-8", 2
        self.queues(sstp_server, sstp)
        self.serve(sstp_server)
        server = ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler)
        server.sstp_url = f"http://127.0.0.1:{sstp_server.server_address[1]}"
        server.timeout, server.forward_private = 2, True
        self.queues(server, hub)
        self.serve(server)
        queue = server.file_root / "api" / "send.txt"
        queue.write_text('{"text":"hello"}\n', encoding="utf-8")
        self.wait_messages(1)
        post(f"http://127.0.0.1:{server.server_address[1]}/v1/send", {"text": "hello"})
        self.wait_messages(2)
        self.assertEqual(FakeSSTP.messages[0], FakeSSTP.messages[1])
        event = {"nickname": "alice", "target": "#test", "text": "event", "private": False}
        (server.file_root / "api" / "events.txt").write_text(json.dumps(event) + "\n", encoding="utf-8")
        self.wait_messages(3)
        post(f"http://127.0.0.1:{server.server_address[1]}/v1/events/irc", event)
        self.wait_messages(4)
        self.assertEqual(FakeSSTP.messages[2], FakeSSTP.messages[3])

    def test_bad_queue_line_is_logged_and_following_line_is_processed(self):
        FakeSSTP.messages = []
        ghost = self.serve(socketserver.TCPServer(("127.0.0.1", 0), FakeSSTP))
        server = ThreadingHTTPServer(("127.0.0.1", 0), sstp.Handler)
        self.addCleanup(server.server_close)
        server.target_host, server.target_port = "127.0.0.1", ghost.server_address[1]
        server.sender, server.charset, server.timeout = "test", "UTF-8", 2
        self.queues(server, sstp)
        with self.assertLogs("sstp", level="ERROR") as logs:
            (server.file_root / "api" / "send.txt").write_bytes(
                b'invalid json\n{"script":"\\\\0hello\\\\e"}\n'
            )
            self.wait_messages(1)
        self.assertIn("Failed to process send.txt", logs.output[0])

    def test_log_reads_support_tail_and_level(self):
        stamp = "2026-12-06 12:00:00,000"
        lines = [f"{stamp} INFO line{i} " + "x" * 300 for i in range(100)]
        lines.insert(50, f"{stamp} ERROR boom")
        lines.insert(51, "  continued detail")
        lines.append(f"{stamp} WARNING last")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("web", "log", "api"):
                (root / name).mkdir()
            (root / "log" / "client.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
            (root / "log" / "empty.log").write_text("", encoding="utf-8")
            server = ThreadingHTTPServer(("127.0.0.1", 0), sstp.Handler)
            server.file_root = root
            server.file_lock = threading.Lock()
            self.serve(server)
            base = f"http://127.0.0.1:{server.server_address[1]}/files/log/"

            def get(name):
                with urlopen(base + name, timeout=3) as response:
                    return response.read().decode().splitlines()

            self.assertEqual(get("client.log?tail=2"), lines[-2:])
            self.assertEqual(get("client.log"), lines)
            self.assertEqual(get("client.log?level=warn"), lines[50:52] + lines[-1:])
            self.assertEqual(get("client.log?level=warn&tail=1"), lines[-1:])
            self.assertEqual(get("client.log?level=error"), lines[50:52])
            self.assertEqual(get("client.log?level=none"), [])
            self.assertEqual(get("empty.log?tail=5"), [])
            for bad in ("tail=0", "tail=x", "level=worn"):
                with self.subTest(bad=bad), self.assertRaises(HTTPError) as error:
                    get("client.log?" + bad)
                self.assertEqual(error.exception.code, 400)
                error.exception.close()
            with self.assertRaises(HTTPError) as error:
                urlopen(base.replace("/log/", "/api/") + "x.txt?tail=1", timeout=3)
            self.assertEqual(error.exception.code, 400)
            error.exception.close()
            with urlopen(base.replace("/files/log/", "/log.html"), timeout=3) as response:
                body = response.read()
                self.assertIn(b"log-fetch", body)
                self.assertIn("<title>SSTP ログ - 伺かHUB</title>".encode(), body)

    def test_file_apis_are_confined_and_preserve_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("web", "log", "api"):
                (root / name).mkdir()
            (root / "web" / "index.html").write_text("index", encoding="utf-8")
            (root / "log" / "service.log").write_text("log", encoding="utf-8")
            (root / "api" / "escape.txt").symlink_to(root / "log" / "service.log")
            for handler in (hub.Handler, irc.Handler, sstp.Handler):
                with self.subTest(service=handler.service):
                    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
                    server.file_root = root
                    server.file_lock = threading.Lock()
                    self.serve(server)
                    base = f"http://127.0.0.1:{server.server_address[1]}"

                    def call(path, method="GET", data=None):
                        with urlopen(Request(base + path, data=data, method=method), timeout=3) as response:
                            return response.read()

                    self.assertEqual(call("/"), b"index")
                    self.assertEqual(call("/files/log/service.log"), b"log")
                    call("/files/api/data.txt", "PUT", b"\xff\x00")
                    call("/files/api/data.txt", "POST", b"tail")
                    self.assertEqual(call("/files/api/data.txt"), b"\xff\x00tail")
                    self.assertEqual(json.loads(call("/files/api/"))["files"], ["data.txt"])
                    for path, method, data in (
                        ("/files/api/data.py", "PUT", b"bad"),
                        ("/files/log/service.log", "PUT", b"bad"),
                        ("/files/api/%2e%2e/log/service.log", "PUT", b"bad"),
                        ("/files/api/escape.txt", "PUT", b"bad"),
                        ("/index.html", "DELETE", None),
                    ):
                        with self.subTest(path=path), self.assertRaises(HTTPError) as error:
                            call(path, method, data)
                        error.exception.close()
                    call("/files/api/data.txt", "DELETE")
                    self.assertEqual((root / "log" / "service.log").read_text(), "log")
                    self.assertEqual((root / "web" / "index.html").read_text(), "index")

    def test_file_write_streams_bodies_larger_than_one_chunk(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("web", "api"):
                (root / name).mkdir()
            server = ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler)
            server.file_root = root
            server.file_lock = threading.Lock()
            self.serve(server)
            def call(method, path, body=None):
                conn = http.client.HTTPConnection(
                    "127.0.0.1", server.server_address[1], timeout=5)
                conn.request(method, path, body=body)
                response = conn.getresponse()
                data = response.read()
                status = response.status
                conn.close()
                return status, data

            payload = b"x" * 200000 + b"\xff\x00tail"
            self.assertEqual(call("PUT", "/files/api/big.txt", payload)[0], 200)
            self.assertEqual((root / "api" / "big.txt").read_bytes(), payload)
            self.assertEqual(call("POST", "/files/api/big.txt", b"more")[0], 200)
            self.assertEqual(call("GET", "/files/api/big.txt")[1], payload + b"more")
            self.assertEqual(json.loads(call("GET", "/files/api/")[1]),
                             {"files": ["big.txt"]})

    def test_file_write_incomplete_body_leaves_target_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("web", "api"):
                (root / name).mkdir()
            (root / "api" / "big.txt").write_bytes(b"original")
            server = ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler)
            server.file_root = root
            server.file_lock = threading.Lock()
            self.serve(server)
            with socket.create_connection(
                    ("127.0.0.1", server.server_address[1]), timeout=5) as sock:
                sock.sendall(
                    b"PUT /files/api/big.txt HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                    b"Content-Length: 10\r\nConnection: close\r\n\r\nabc")
                sock.shutdown(socket.SHUT_WR)
                response = bytearray()
                while chunk := sock.recv(4096):
                    response.extend(chunk)
            self.assertIn(b" 400 ", bytes(response))
            self.assertEqual((root / "api" / "big.txt").read_bytes(), b"original")


class IRCTests(unittest.IsolatedAsyncioTestCase):
    def _auto_bot(self, auto, channels=("#test",), narutors=(), **overrides):
        values = dict(nick="bot", username="test", use_hub=False,
                      hub_url="http://127.0.0.1:1", hub_timeout=1,
                      channel=list(channels), away_timeout=30,
                      auto=list(auto), rejoin_delay=0, rejoin_max_attempts=5,
                      invite_cooldown=60)
        values.update(overrides)
        bot = irc.IRC(SimpleNamespace(**values))
        bot.narutors = list(narutors)
        bot.registered = True
        sent = []

        async def send_upstream(line):
            sent.append(line)
        bot.send_upstream = send_upstream
        return bot, sent

    async def _wait_until(self, predicate):
        for _ in range(100):
            if predicate():
                return
            await asyncio.sleep(0.02)
        self.fail("condition was not met in time")

    async def _cancel_rejoins(self, bot):
        for task in list(bot._rejoin_tasks.values()):
            task.cancel()
        if bot._rejoin_tasks:
            await asyncio.gather(*bot._rejoin_tasks.values(), return_exceptions=True)

    def _fake_client(self, bot):
        class FakeWriter:
            def __init__(self):
                self.sent = []
                self.transport = self

            def get_write_buffer_size(self):
                return 0

            def write(self, data):
                self.sent.append(data)

            def close(self):
                pass

        writer = FakeWriter()
        bot.clients.add(writer)
        return writer

    async def test_disabled_hub_does_not_enqueue_incoming_or_own_events(self):
        args = SimpleNamespace(nick="bot", username="test", use_hub=False,
                               hub_url="http://127.0.0.1:1", hub_timeout=1)
        bot = irc.IRC(args)
        bot.enqueue_event("alice", "#test", "incoming", False)
        bot.enqueue_event("bot", "#test", "own", False, own=True)
        self.assertTrue(bot.events.empty())

    async def test_names_reply_replaces_stale_member_modes(self):
        args = SimpleNamespace(nick="bot", username="test", use_hub=False,
                               hub_url="http://127.0.0.1:1", hub_timeout=1)
        bot = irc.IRC(args)
        bot.update_state("alice!user@host", "JOIN", ["#test"])
        bot.update_state("server", "353", ["bot", "=", "#test", "@alice"])
        key = irc.irc_fold("#test")
        self.assertEqual(bot.member_modes[key][irc.irc_fold("alice")], {"o"})
        bot.update_state("server", "353", ["bot", "=", "#test", "alice"])
        self.assertEqual(bot.member_modes[key][irc.irc_fold("alice")], set())

    def test_irc_fold_respects_casemapping_and_keeps_non_ascii(self):
        self.assertEqual(irc.irc_fold("Ab[\\]^Ä", "rfc1459"), "ab{|}~Ä")
        self.assertEqual(irc.irc_fold("Ab[\\]^Ä", "ascii"), "ab[\\]^Ä")
        self.assertEqual(irc.irc_fold("Ab[\\]^Ä", "rfc1459-strict"), "ab{|}^Ä")

    def test_line_helpers_strip_tags_decode_and_length(self):
        self.assertEqual(irc.strip_tags("@time=now :alice PRIVMSG #test :hi"),
                         ":alice PRIVMSG #test :hi")
        self.assertEqual(irc.decode_line("café\r\n".encode("latin-1")), "café")
        self.assertTrue(irc.line_too_long(b"x" * 600 + b"\n", irc.CLIENT_TAG_EXTRA))
        tagged = b"@t=" + b"x" * 600 + b" PRIVMSG #test :hi\r\n"
        self.assertFalse(irc.line_too_long(tagged, irc.CLIENT_TAG_EXTRA))
        huge = b"@t=" + b"x" * 9000 + b" PRIVMSG #test :hi\r\n"
        self.assertTrue(irc.line_too_long(huge, irc.CLIENT_TAG_EXTRA))

    def test_isupport_negation_defaults_and_cleared_topic(self):
        args = SimpleNamespace(nick="bot", username="test", use_hub=False,
                               hub_url="http://127.0.0.1:1", hub_timeout=1)
        bot = irc.IRC(args)
        bot.update_state("server", "005", ["bot", "CHANTYPES=#", "CASEMAPPING=ascii",
                                           "PREFIX=(ov)@+", "STATUSMSG=@", "NICKLEN=12",
                                           "are supported by this server"])
        self.assertEqual(bot.chantypes, "#")
        self.assertEqual(bot.fold("[A]"), "[a]")
        self.assertEqual(bot.statusmsg, "@")
        self.assertEqual(bot.nicklen, 12)
        self.assertEqual(bot._channel_name("@#chan"), "#chan")
        self.assertIsNone(bot._channel_name("+chan"))
        bot.update_state("alice!u@host", "TOPIC", ["#chan", "hello"])
        self.assertEqual(bot.topics[bot.fold("#chan")], "hello")
        bot.update_state("alice!u@host", "TOPIC", ["#chan", ""])
        self.assertNotIn(bot.fold("#chan"), bot.topics)
        bot.update_state("server", "005", ["bot", "-CHANTYPES", "-CASEMAPPING",
                                           "are supported by this server"])
        self.assertEqual(bot.chantypes, "#&")
        self.assertEqual(bot.fold("[A]"), "{a}")

    async def test_channel_log_sanitizes_windows_invalid_characters(self):
        with tempfile.TemporaryDirectory() as directory:
            log = irc.ChannelLog(Path(directory) / "log")
            name = log._path("#a:b*c?d").name
            self.assertRegex(name, r"^#a_b_c_d-[0-9a-f]{8}\.log$")
            self.assertNotEqual(name, log._path("#a_b_c_d").name)
            self.assertEqual(log._path("#plain").name, "#plain.log")
            log.append("#a:b*c?d", ["hello"])
            self.assertTrue((Path(directory) / "log" / name).is_file())

    async def test_state_snapshot_and_dm_memory(self):
        args = SimpleNamespace(nick="bot", username="test", use_hub=False,
                               hub_url="http://127.0.0.1:1", hub_timeout=1,
                               channel=[], away_timeout=30)
        bot = irc.IRC(args)
        bot.registered = True
        sent = []

        async def send_upstream(line):
            sent.append(line)
        bot.send_upstream = send_upstream
        with tempfile.TemporaryDirectory() as directory:
            bot.chat_log = irc.ChannelLog(Path(directory) / "log")
            await bot.handle_upstream(":bot!test@hub JOIN :#test")
            await bot.handle_upstream(":server 353 bot = #test :@alice bob")
            await bot.handle_upstream(":server 366 bot #test :End of /NAMES list.")
            await bot.handle_upstream(":server 332 bot #test :welcome topic")
            await bot.handle_upstream(":alice!alice@host PRIVMSG bot :hello dm")
            await bot.handle_upstream(":alice!alice@host PRIVMSG bot :\x01ACTION waves\x01")
            await bot.send_command("PRIVMSG alice :own dm")
            await bot.send_command("PRIVMSG #test :channel text")
            state = bot.state_snapshot()
        self.assertEqual(state["nick"], "bot")
        self.assertEqual(state["channels"][0]["topic"], "welcome topic")
        self.assertFalse(state["channels"][0]["names_pending"])
        members = {(m["nick"], m["mark"]) for m in state["channels"][0]["members"]}
        self.assertEqual(members, {("alice", "@"), ("bob", ""), ("bot", "")})
        self.assertEqual(state["channels"][0]["log_file"], "#test.log")
        self.assertEqual(len(state["dms"]), 1)
        messages = state["dms"][0]["messages"]
        self.assertEqual([(m["nick"], m["own"], m["action"]) for m in messages],
                         [("alice", False, False), ("alice", False, True), ("bot", True, False)])
        for index in range(105):
            bot.record_dm("carol", "carol", f"msg {index}", False)
        carol = bot.state_snapshot()["dms"][-1]
        self.assertEqual(len(carol["messages"]), 100)
        self.assertEqual(carol["messages"][0]["text"], "msg 5")

    async def test_away_pending_expires_after_timeout(self):
        args = SimpleNamespace(nick="bot", username="test", use_hub=False,
                               hub_url="http://127.0.0.1:1", hub_timeout=1,
                               channel=[], away_timeout=30)
        bot = irc.IRC(args)
        bot.registered = True
        sent = []

        async def send_upstream(line):
            sent.append(line)
        bot.send_upstream = send_upstream
        bot.own_away_pending = True
        bot.own_away_pending_since = irc.time.monotonic() - 1000
        await bot.refresh_away()
        self.assertEqual(sent, ["AWAY :No clients connected"])
        self.assertTrue(bot.own_away_pending)

    def test_select_log_keyword_search_includes_continuations(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "x.log"
            path.write_text(
                "2026-01-01 00:00:00,000 INFO first record\n"
                "continuation with needle here\n"
                "2026-01-01 00:00:01,000 WARNING other record\n"
                "2026-01-01 00:00:02,000 INFO needle in header\n",
                encoding="utf-8")
            found = web_api.select_log(path, None, None, "needle").decode()
            self.assertIn("first record", found)
            self.assertIn("continuation with needle", found)
            self.assertIn("needle in header", found)
            self.assertNotIn("other record", found)
            levelled = web_api.select_log(path, 1, "warn", "record").decode()
            self.assertIn("other record", levelled)
            self.assertNotIn("first record", levelled)
            tail_lines = web_api.select_log(path, 2, None).decode()
            self.assertEqual(len(tail_lines.rstrip("\n").splitlines()), 2)

    def test_browser_write_guard(self):
        def guard(headers):
            handler = hub.Handler.__new__(hub.Handler)
            handler.headers = headers
            replied = []
            handler.reply = lambda status, body, cors=False: replied.append(status)
            return handler.check_write_allowed(), replied

        self.assertEqual(guard({}), (True, []))
        self.assertEqual(guard({"Origin": "http://127.0.0.1:8090",
                                "Host": "127.0.0.1:8090",
                                "X-Ukagaka-Request": "1"}), (True, []))
        self.assertEqual(guard({"Origin": "http://evil.example",
                                "Host": "127.0.0.1:8090",
                                "X-Ukagaka-Request": "1"}), (False, [403]))
        self.assertEqual(guard({"Origin": "http://rebind.example:8090",
                                "Host": "rebind.example:8090",
                                "X-Ukagaka-Request": "1"}), (False, [403]))
        self.assertEqual(guard({"Origin": "http://127.0.0.1:8090",
                                "Host": "127.0.0.1:8090"}), (False, [403]))

    async def test_channel_log_rotates_by_size(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(irc, "LOG_MAX_BYTES", 40):
            log = irc.ChannelLog(Path(directory) / "log")
            for index in range(10):
                log.append("#test", [f"line {index} xxxxxxxxxx"])
            current = Path(directory) / "log" / "#test.log"
            self.assertTrue(Path(str(current) + ".1").is_file())
            self.assertIn("line 9 xxxxxxxxxx", current.read_text(encoding="utf-8"))
            self.assertLessEqual(current.stat().st_size, 40)

    async def test_channel_log_records_mirc_style_lines(self):
        args = SimpleNamespace(nick="bot", username="test", use_hub=False,
                               hub_url="http://127.0.0.1:1", hub_timeout=1)
        bot = irc.IRC(args)
        bot.registered = True
        sent = []

        async def send_upstream(line):
            sent.append(line)
        bot.send_upstream = send_upstream
        with tempfile.TemporaryDirectory() as directory:
            bot.chat_log = irc.ChannelLog(Path(directory) / "log")
            await bot.handle_upstream(":bot!test@hub JOIN :#test")
            await bot.handle_upstream(":alice!alice@host JOIN :#test")
            await bot.handle_upstream(":alice!alice@host PRIVMSG #test :hello")
            await bot.handle_upstream(":alice!alice@host PRIVMSG #test :\x01ACTION waves\x01")
            await bot.send_command("PRIVMSG #test :own words")
            await bot.handle_upstream(":alice!alice@host NICK :alice2")
            await bot.handle_upstream(":alice2!alice@host PART #test :bye")
            await bot.handle_upstream(":bob!bob@host PRIVMSG #other :not logged")
            bot.chat_log.close_all()
            lines = (Path(directory) / "log" / "#test.log").read_text(encoding="utf-8").splitlines()
            self.assertFalse((Path(directory) / "log" / "#other.log").exists())
        self.assertRegex(lines[0], r"^Session Start: \w{3} \w{3} \d{2} \d{2}:\d{2}:\d{2} \d{4}$")
        self.assertEqual(lines[1], "Session Ident: #test")
        self.assertRegex(lines[2], r"^\[\d{2}:\d{2}\] \* Now talking in #test$")
        self.assertRegex(lines[3], r"^\[\d{2}:\d{2}\] \* alice \(alice@host\) has joined #test$")
        self.assertRegex(lines[4], r"^\[\d{2}:\d{2}\] <alice> hello$")
        self.assertRegex(lines[5], r"^\[\d{2}:\d{2}\] \* alice waves$")
        self.assertRegex(lines[6], r"^\[\d{2}:\d{2}\] <bot> own words$")
        self.assertRegex(lines[7], r"^\[\d{2}:\d{2}\] \* alice is now known as alice2$")
        self.assertRegex(lines[8], r"^\[\d{2}:\d{2}\] \* alice2 \(alice@host\) has left #test \(bye\)$")
        self.assertRegex(lines[9], r"^Session Close: \w{3} \w{3} \d{2} \d{2}:\d{2}:\d{2} \d{4}$")
        self.assertEqual(len(lines), 10)
        self.assertEqual(sent, ["PRIVMSG #test :own words"])

    async def test_initial_connect_failure_retries_instead_of_stopping(self):
        class StopRetry(Exception):
            pass

        args = SimpleNamespace(
            server="irc.example", port=6697, tls=False, nick="bot",
            username="bot", password_env=None, realname="test", channel=[],
            connect_timeout=15,
        )
        bot = irc.IRC(args)

        async def stop_sleep(delay):
            self.assertEqual(delay, 1)
            raise StopRetry

        with patch.object(
            irc.asyncio, "open_connection",
            side_effect=ConnectionRefusedError("refused"),
        ) as connect, patch.object(irc.asyncio, "sleep", new=stop_sleep):
            with self.assertRaises(StopRetry):
                await bot.run_upstream()
        connect.assert_awaited_once()

    async def test_queued_command_uses_normal_irc_send(self):
        sent = []

        async def send_command(line):
            sent.append(line)

        server = SimpleNamespace(bot=SimpleNamespace(send_command=send_command),
                                 loop=asyncio.get_running_loop())
        await asyncio.to_thread(irc.process_queued_command, server, {"line": "PRIVMSG #one :hello"})
        self.assertEqual(sent, ["PRIVMSG #one :hello"])

    def test_command_timeout_comes_from_bot_args_with_default(self):
        self.assertEqual(irc._command_timeout(SimpleNamespace()), 10)
        bot = SimpleNamespace(args=SimpleNamespace(command_timeout=3.5))
        self.assertEqual(irc._command_timeout(SimpleNamespace(bot=bot)), 3.5)
        server = SimpleNamespace(command_timeout=7)
        self.assertEqual(irc._command_timeout(server), 7)

    async def test_http_command_sends_and_forwards_own_message(self):
        args = SimpleNamespace(nick="bot", username="test", use_hub=True, hub_url="http://hub", hub_timeout=1)
        bot = irc.IRC(args)
        bot.registered = True
        lines = []

        async def send_upstream(line):
            lines.append(line)
        bot.send_upstream = send_upstream
        server = ThreadingHTTPServer(("127.0.0.1", 0), irc.Handler)
        server.bot = bot
        server.loop = asyncio.get_running_loop()
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        url = f"http://127.0.0.1:{server.server_address[1]}/v1/command"
        try:
            status, response = await asyncio.to_thread(post, url, {"line": "PRIVMSG #test :hello"})
            self.assertEqual((status, response), (200, {"status": "sent"}))
            self.assertEqual(lines, ["PRIVMSG #test :hello"])
            self.assertEqual(bot.events.get_nowait()["own"], True)
            bot.registered = False
            with self.assertRaises(HTTPError) as error:
                await asyncio.to_thread(post, url, {"line": "PRIVMSG #test :later"})
            self.assertEqual(error.exception.code, 502)
            error.exception.close()
        finally:
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            thread.join()

    async def test_http_send_posts_privmsg_without_hub_event(self):
        args = SimpleNamespace(nick="bot", username="test", use_hub=True,
                               hub_url="http://hub", hub_timeout=1,
                               channel=["#test"], away_timeout=30)
        bot = irc.IRC(args)
        bot.registered = True
        bot.joined[irc.irc_fold("#test")] = "#test"
        lines = []

        async def send_upstream(line):
            lines.append(line)
        bot.send_upstream = send_upstream
        server = ThreadingHTTPServer(("127.0.0.1", 0), irc.Handler)
        server.bot = bot
        server.loop = asyncio.get_running_loop()
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        url = f"http://127.0.0.1:{server.server_address[1]}/v1/send"
        try:
            status, response = await asyncio.to_thread(
                post, url, {"target": "#test", "text": "hello"})
            self.assertEqual((status, response), (200, {"status": "sent"}))
            self.assertEqual(lines, ["PRIVMSG #test :hello"])
            self.assertTrue(bot.events.empty())

            status, _response = await asyncio.to_thread(
                post, url, {"target": "alice", "text": "dm hello"})
            self.assertEqual(status, 200)
            self.assertEqual(lines[-1], "PRIVMSG alice :dm hello")
            self.assertTrue(bot.events.empty())

            for bad, code in (({"target": "#other", "text": "hi"}, 400),
                              ({"target": "#test", "text": "   "}, 400),
                              ({"target": "#test", "text": "a\nb"}, 400),
                              ({"target": "#test", "text": "hi", "x": 1}, 400),
                              ({"target": "#test",
                                "text": "x" * 600}, 400)):
                with self.assertRaises(HTTPError) as error:
                    await asyncio.to_thread(post, url, bad)
                self.assertEqual(error.exception.code, code)
                error.exception.close()

            bot.registered = False
            with self.assertRaises(HTTPError) as error:
                await asyncio.to_thread(
                    post, url, {"target": "#test", "text": "later"})
            self.assertEqual(error.exception.code, 503)
            error.exception.close()
        finally:
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            thread.join()

    async def test_upstream_event_crosses_all_three_services(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        FakeSSTP.messages = []
        ghost = socketserver.TCPServer(("127.0.0.1", 0), FakeSSTP)
        ghost_thread = threading.Thread(target=ghost.serve_forever)
        ghost_thread.start()
        sstp_server = ThreadingHTTPServer(("127.0.0.1", 0), sstp.Handler)
        sstp_server.target_host = "127.0.0.1"
        sstp_server.target_port = ghost.server_address[1]
        sstp_server.sender = "test"
        sstp_server.charset = "UTF-8"
        sstp_server.timeout = 2
        sstp_server.use_target, sstp_server.use_hub = True, False
        sstp_server.hub_url = "http://127.0.0.1:1"
        sstp_server.file_root = Path(directory.name) / "sstp"
        (sstp_server.file_root / "api").mkdir(parents=True)
        sstp_server.file_lock = threading.Lock()
        sstp_stop, sstp_worker = sstp.start_queues(sstp_server)
        sstp_thread = threading.Thread(target=sstp_server.serve_forever)
        sstp_thread.start()
        hub_server = ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler)
        hub_server.sstp_url = f"http://127.0.0.1:{sstp_server.server_address[1]}"
        hub_server.timeout = 3
        hub_server.forward_private = False
        hub_server.use_sstp = True
        hub_server.use_voice = False
        hub_server.voice_url = "http://127.0.0.1:1"
        hub_server.use_irc = False
        hub_server.irc_url = "http://127.0.0.1:1"
        hub_server.irc_target = "#test"
        hub_server.file_root = Path(directory.name) / "hub"
        (hub_server.file_root / "api").mkdir(parents=True)
        hub_server.file_lock = threading.Lock()
        hub_stop, hub_worker = hub.start_queues(hub_server)
        hub_thread = threading.Thread(target=hub_server.serve_forever)
        hub_thread.start()

        got_join = asyncio.Event()
        upstream_done = asyncio.Event()
        upstream_lines = []

        async def upstream(reader, writer):
            try:
                upstream_lines.append((await reader.readline()).decode().strip())
                upstream_lines.append((await reader.readline()).decode().strip())
                writer.write(b":server 001 bot :welcome\r\n")
                await writer.drain()
                upstream_lines.append((await reader.readline()).decode().strip())
                writer.write(
                    b":bot!u@host JOIN :#test\r\n"
                    b":server 353 bot = #test :bot @alice\r\n"
                    b":server 366 bot #test :end\r\n"
                    b":alice!u@host PRIVMSG #test :hello\r\n"
                )
                await writer.drain()
                got_join.set()
                while line := await reader.readline():
                    upstream_lines.append(line.decode().strip())
            finally:
                writer.close()
                await writer.wait_closed()
                upstream_done.set()

        irc_server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        args = SimpleNamespace(
            server="127.0.0.1", port=irc_server.sockets[0].getsockname()[1],
            tls=False, nick="bot", username="test", realname="test",
            password_env=None, channel=["#test"],
            use_hub=True,
            hub_url=f"http://127.0.0.1:{hub_server.server_address[1]}",
            hub_timeout=3,
        )
        bot = irc.IRC(args)
        upstream_task = asyncio.create_task(bot.run_upstream())
        event_task = asyncio.create_task(bot.event_sender())
        try:
            await asyncio.wait_for(got_join.wait(), 2)
            for _ in range(250):
                if FakeSSTP.messages:
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(FakeSSTP.messages, "IRC event did not reach SSTP")
            self.assertIn(b"Script: \\1[#test] alice: hello\\e\r\n", FakeSSTP.messages[0])
            self.assertEqual(upstream_lines[:4], [
                "CAP LS 302", "NICK bot", "USER test 0 * :test", "JOIN #test",
            ])
        finally:
            upstream_task.cancel()
            event_task.cancel()
            await asyncio.gather(upstream_task, event_task, return_exceptions=True)
            await asyncio.wait_for(upstream_done.wait(), 2)
            irc_server.close()
            await irc_server.wait_closed()
            hub_stop.set()
            sstp_stop.set()
            await asyncio.to_thread(hub_worker.join)
            await asyncio.to_thread(sstp_worker.join)
            for server, thread in (
                (hub_server, hub_thread), (sstp_server, sstp_thread), (ghost, ghost_thread)
            ):
                await asyncio.to_thread(server.shutdown)
                server.server_close()
                thread.join()

    async def test_stopping_sends_quit_and_waits_for_server_close(self):
        received = []
        done = asyncio.Event()

        async def upstream(reader, writer):
            try:
                while line := await reader.readline():
                    received.append(line.decode().strip())
                    if line.startswith(b"USER "):
                        writer.write(b":server 001 bot :welcome\r\n")
                        await writer.drain()
                    if line.startswith(b"QUIT"):
                        writer.write(b"ERROR :Closing Link\r\n")
                        await writer.drain()
                        break
            finally:
                writer.close()
                await writer.wait_closed()
                done.set()

        server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        args = SimpleNamespace(
            server="127.0.0.1", port=server.sockets[0].getsockname()[1],
            tls=False, nick="bot", username="test", realname="test",
            password_env=None, channel=[], use_hub=False, hub_url="http://hub", hub_timeout=1,
        )
        bot = irc.IRC(args)
        task = asyncio.create_task(bot.run_upstream())
        try:
            for _ in range(100):
                if bot.registered:
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(bot.registered)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(done.wait(), 3)
            self.assertIn("QUIT :Shutting down", received)
        finally:
            server.close()
            await server.wait_closed()

    async def test_client_registers_sees_channel_and_sends_commands(self):
        args = SimpleNamespace(nick="bot", username="test", use_hub=False, hub_url="http://hub", hub_timeout=1)
        bot = irc.IRC(args)
        upstream = []
        bot.registered = True
        bot.joined["#test"] = "#test"
        bot.members["#test"] = {"bot": "bot", "alice": "@alice"}
        bot.topics["#test"] = "topic"

        async def send_upstream(line):
            upstream.append(line)
        bot.send_upstream = send_upstream
        server = await asyncio.start_server(bot.client_session, "127.0.0.1", 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        try:
            writer.write(b"CAP LS 302\r\nNICK guest\r\nUSER guest 0 * :guest\r\nCAP END\r\n")
            await writer.drain()
            lines = [(await asyncio.wait_for(reader.readline(), 2)).decode().strip() for _ in range(12)]
            self.assertIn(":hub CAP * LS :", lines)
            self.assertIn(":guest!test@hub NICK :bot", lines)
            self.assertIn(":hub 332 bot #test :topic", lines)
            self.assertIn(":hub 353 bot = #test :bot @alice", lines)
            welcome = [line.split()[1] for line in lines if line.startswith(":hub 00")]
            self.assertEqual(welcome, ["001", "002", "003", "004", "005"])
            writer.write(b"PRIVMSG #test :hello\r\nWHO #test\r\nPING :test\r\n")
            await writer.drain()
            for _ in range(100):
                if "PING :test" in upstream:
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(upstream, ["PRIVMSG #test :hello", "WHO #test", "PING :test"])
            await bot.handle_upstream(":server PONG server :test")
            self.assertEqual((await asyncio.wait_for(reader.readline(), 2)).strip(), b":hub PONG hub :test")
            await bot.handle_upstream(":alice!u@host PRIVMSG #test :hello")
            self.assertEqual(
                (await asyncio.wait_for(reader.readline(), 2)).strip(),
                b":alice!u@host PRIVMSG #test :hello",
            )
        finally:
            writer.close()
            await writer.wait_closed()
            server.close()
            await server.wait_closed()

    async def test_auto_op_only_for_trusted_joiner_when_bot_is_op(self):
        bot, sent = self._auto_bot(["op"], narutors=["alice", "carol", "dave"])
        client = self._fake_client(bot)
        await bot.handle_upstream(":bot!u@host JOIN :#test")
        await bot.handle_upstream(":server 353 bot = #test :@bot")
        await bot.handle_upstream(":Alice!u@host JOIN :#test")
        self.assertEqual(sent, ["MODE #test +o Alice"])
        self.assertTrue(any(b"JOIN" in data and b"Alice" in data for data in client.sent))
        await bot.handle_upstream(":bob!u@host JOIN :#test")
        self.assertEqual(sent, ["MODE #test +o Alice"])
        await bot.handle_upstream(":carol!u@host JOIN :#test")
        self.assertEqual(sent[-1], "MODE #test +o carol")
        await bot.handle_upstream(":server MODE #test +o carol")
        await bot.handle_upstream(":carol!u@host JOIN :#test")
        self.assertEqual(sent.count("MODE #test +o carol"), 1)
        await bot.handle_upstream(":bot!u@host JOIN :#other")
        await bot.handle_upstream(":server 353 bot = #other :bot dave")
        await bot.handle_upstream(":dave!u@host JOIN :#other")
        self.assertNotIn("MODE #other +o dave", sent)

        disabled, disabled_sent = self._auto_bot([], narutors=["alice"])
        await disabled.handle_upstream(":bot!u@host JOIN :#test")
        await disabled.handle_upstream(":server 353 bot = #test :@bot")
        await disabled.handle_upstream(":alice!u@host JOIN :#test")
        self.assertEqual(disabled_sent, [])

    async def _op_retake_join(self, bot, channel, names):
        key = bot.fold(channel)
        bot.own_pending_joins.add(key)
        bot._pending_join_names[key] = channel
        await bot.handle_upstream(f":bot!u@host JOIN :{channel}")
        await bot.handle_upstream(f":server 353 bot = {channel} :{names}")

    async def test_op_retake_once_per_solo_episode_after_part_and_quit(self):
        bot, sent = self._auto_bot(["op-retake"], channels=("#cfg",))
        await self._op_retake_join(bot, "#cfg", "bot alice carol")
        await bot.handle_upstream(":server 366 bot #cfg :End of NAMES")
        self.assertEqual(sent, [])
        await bot.handle_upstream(":alice!u@host PART #cfg :bye")
        self.assertEqual(sent, [])
        await bot.handle_upstream(":carol!u@host QUIT :bye")
        self.assertEqual(sent, ["PART #cfg", "JOIN #cfg"])
        await bot.handle_upstream(":bot!u@host PART #cfg :bye")
        await self._op_retake_join(bot, "#cfg", "bot")
        await bot.handle_upstream(":server 366 bot #cfg :End of NAMES")
        self.assertEqual(sent, ["PART #cfg", "JOIN #cfg"])
        await bot.handle_upstream(":alice!u@host JOIN :#cfg")
        await bot.handle_upstream(":alice!u@host PART #cfg :bye")
        self.assertEqual(sent, ["PART #cfg", "JOIN #cfg", "PART #cfg", "JOIN #cfg"])

    async def test_op_retake_triggers_on_kick_and_on_mode_loss_while_solo(self):
        bot, sent = self._auto_bot(["op-retake"], channels=("#cfg",))
        await self._op_retake_join(bot, "#cfg", "@bot alice")
        await bot.handle_upstream(":server 366 bot #cfg :End of NAMES")
        await bot.handle_upstream(":server MODE #cfg -o bot")
        self.assertEqual(sent, [])
        await bot.handle_upstream(":op!u@host KICK #cfg alice :bye")
        self.assertEqual(sent, ["PART #cfg", "JOIN #cfg"])

        bot, sent = self._auto_bot(["op-retake"], channels=("#cfg",))
        await self._op_retake_join(bot, "#cfg", "@bot alice")
        await bot.handle_upstream(":server 366 bot #cfg :End of NAMES")
        await bot.handle_upstream(":alice!u@host PART #cfg :bye")
        self.assertEqual(sent, [])
        await bot.handle_upstream(":server MODE #cfg -o bot")
        self.assertEqual(sent, ["PART #cfg", "JOIN #cfg"])

    async def test_op_retake_waits_for_end_of_names(self):
        bot, sent = self._auto_bot(["op-retake"], channels=("#cfg",))
        await self._op_retake_join(bot, "#cfg", "bot alice")
        await bot.handle_upstream(":alice!u@host PART #cfg :bye")
        self.assertEqual(sent, [])
        await bot.handle_upstream(":server 366 bot #cfg :End of NAMES")
        self.assertEqual(sent, ["PART #cfg", "JOIN #cfg"])

    async def test_op_retake_not_when_disabled_or_op_only_or_nonconfig_channel(self):
        for auto in ([], ["op"]):
            bot, sent = self._auto_bot(auto, channels=("#cfg",), narutors=["alice"])
            await self._op_retake_join(bot, "#cfg", "bot alice")
            await bot.handle_upstream(":server 366 bot #cfg :End of NAMES")
            await bot.handle_upstream(":alice!u@host PART #cfg :bye")
            self.assertEqual(sent, [], auto)

        bot, sent = self._auto_bot(["op-retake"], channels=("#cfg",))
        await self._op_retake_join(bot, "#other", "bot alice")
        await bot.handle_upstream(":server 366 bot #other :End of NAMES")
        await bot.handle_upstream(":alice!u@host PART #other :bye")
        self.assertEqual(sent, [])

    async def test_op_retake_failed_rejoin_is_not_retried_in_same_solo_episode(self):
        bot, sent = self._auto_bot(["op-retake"], channels=("#cfg",))
        await self._op_retake_join(bot, "#cfg", "bot alice")
        await bot.handle_upstream(":server 366 bot #cfg :End of NAMES")
        await bot.handle_upstream(":alice!u@host PART #cfg :bye")
        self.assertEqual(sent, ["PART #cfg", "JOIN #cfg"])
        await bot.handle_upstream(":bot!u@host PART #cfg :bye")
        await bot.handle_upstream(":server 474 bot #cfg :banned")
        await self._op_retake_join(bot, "#cfg", "bot")
        await bot.handle_upstream(":server 366 bot #cfg :End of NAMES")
        self.assertEqual(sent, ["PART #cfg", "JOIN #cfg"])
        await bot.handle_upstream(":alice!u@host JOIN :#cfg")
        await bot.handle_upstream(":alice!u@host PART #cfg :bye")
        self.assertEqual(sent, ["PART #cfg", "JOIN #cfg", "PART #cfg", "JOIN #cfg"])

    async def test_auto_join_invite_trusted_only_with_cooldown_and_broadcast(self):
        bot, sent = self._auto_bot(["join-invite"], channels=("#cfg",),
                                   narutors=["alice"], invite_cooldown=60)
        client = self._fake_client(bot)
        await bot.handle_upstream(":alice!u@host INVITE bot :#new")
        self.assertEqual(sent, ["JOIN #new"])
        self.assertTrue(any(b"INVITE" in data for data in client.sent))
        self.assertIn(bot.fold("#new"), bot.own_pending_joins)
        await bot.handle_upstream(":alice!u@host INVITE bot :#new")
        await bot.handle_upstream(":bob!u@host INVITE bot :#other")
        self.assertEqual(sent, ["JOIN #new"])
        await bot.handle_upstream(":server 474 bot #new :banned")
        self.assertNotIn(bot.fold("#new"), bot.own_pending_joins)
        await bot.handle_upstream(":alice!u@host INVITE bot :#new")
        self.assertEqual(sent, ["JOIN #new"])
        key = bot.fold("#new")
        channel, moment = bot._invite_attempts[key]
        bot._invite_attempts[key] = (channel, moment - 61)
        await bot.handle_upstream(":alice!u@host INVITE bot :#new")
        self.assertEqual(sent, ["JOIN #new", "JOIN #new"])
        await bot.handle_upstream(":bot!u@host JOIN :#new")
        channel, moment = bot._invite_attempts[key]
        bot._invite_attempts[key] = (channel, moment - 61)
        await bot.handle_upstream(":alice!u@host INVITE bot :#new")
        self.assertEqual(sent, ["JOIN #new", "JOIN #new"])

        disabled, disabled_sent = self._auto_bot([], narutors=["alice"])
        await disabled.handle_upstream(":alice!u@host INVITE bot :#new")
        self.assertEqual(disabled_sent, [])

    async def test_auto_rejoin_only_config_channel_after_kick(self):
        bot, sent = self._auto_bot(["rejoin"], channels=("#cfg",))
        try:
            await bot.handle_upstream(":bot!u@host JOIN :#cfg")
            await bot.handle_upstream(":bot!u@host JOIN :#side")
            await bot.handle_upstream(":op!u@host KICK #side bot :bye")
            await asyncio.sleep(0.05)
            self.assertEqual(sent, [])
            await bot.handle_upstream(":op!u@host KICK #cfg bot :bye")
            await self._wait_until(lambda: "JOIN #cfg" in sent)
            await bot.handle_upstream(":bot!u@host JOIN :#cfg")
            await self._wait_until(lambda: not bot._rejoin_tasks)
            await asyncio.sleep(0.03)
            self.assertEqual(sent.count("JOIN #cfg"), 1)
            await bot.handle_upstream(":bot!u@host PART #cfg :bye")
            await asyncio.sleep(0.05)
            self.assertEqual(sent.count("JOIN #cfg"), 1)
            await bot.handle_upstream(":bot!u@host JOIN :#cfg")
            await bot.handle_upstream(":alice!u@host JOIN :#cfg")
            await bot.handle_upstream(":op!u@host KICK #cfg alice :bye")
            await asyncio.sleep(0.05)
            self.assertEqual(sent.count("JOIN #cfg"), 1)
        finally:
            await self._cancel_rejoins(bot)

    async def test_auto_rejoin_stops_after_max_failed_attempts(self):
        bot, sent = self._auto_bot(["rejoin"], channels=("#cfg",), rejoin_max_attempts=2)
        try:
            await bot.handle_upstream(":bot!u@host JOIN :#cfg")
            with self.assertLogs("irc", level="WARNING") as logs:
                await bot.handle_upstream(":op!u@host KICK #cfg bot :bye")
                await self._wait_until(lambda: sent.count("JOIN #cfg") == 1)
                await bot.handle_upstream(":server 474 bot #cfg :banned")
                await self._wait_until(lambda: sent.count("JOIN #cfg") == 2)
                await bot.handle_upstream(":server 474 bot #cfg :banned")
                await self._wait_until(lambda: not bot._rejoin_tasks)
                await asyncio.sleep(0.03)
            self.assertEqual(sent.count("JOIN #cfg"), 2)
            self.assertTrue(any("gave up" in message for message in logs.output))
        finally:
            await self._cancel_rejoins(bot)

    async def test_auto_rejoin_attempts_are_shared_across_kicks(self):
        bot, sent = self._auto_bot(["rejoin"], channels=("#cfg",), rejoin_max_attempts=2)
        try:
            await bot.handle_upstream(":bot!u@host JOIN :#cfg")
            for expected in (1, 2):
                await bot.handle_upstream(":op!u@host KICK #cfg bot :bye")
                await self._wait_until(lambda: sent.count("JOIN #cfg") == expected)
                await bot.handle_upstream(":bot!u@host JOIN :#cfg")
                await self._wait_until(lambda: not bot._rejoin_tasks)
            self.assertEqual(sent.count("JOIN #cfg"), 2)
            with self.assertLogs("irc", level="WARNING") as logs:
                await bot.handle_upstream(":op!u@host KICK #cfg bot :bye")
            await asyncio.sleep(0.03)
            self.assertEqual(sent.count("JOIN #cfg"), 2)
            self.assertTrue(any("stopped after" in message for message in logs.output))
        finally:
            await self._cancel_rejoins(bot)

    def test_narutors_parsing_ignores_comments_blanks_and_bad_lines(self):
        with self.assertLogs("irc", level="WARNING") as logs:
            names = irc.parse_narutors(
                [" alice ", "", "# note", "  # indented", "bob\r",
                 "bad nick", "bad\x01nick", "alice", "*"])
        self.assertEqual(names, ["alice", "bob", "alice", "*"])
        self.assertEqual(len(logs.output), 2)

    def test_narutors_search_order_and_missing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_dir, work, home = root / "cfg", root / "work", root / "home"
            for folder in (config_dir, work, home):
                folder.mkdir()
            (config_dir / ".narutors").write_text("fromconfig\n", encoding="utf-8")
            (work / ".narutors").write_text("fromcwd\n", encoding="utf-8")
            (home / ".narutors").write_text("fromhome\n", encoding="utf-8")
            previous = os.getcwd()
            os.chdir(work)
            try:
                with patch.dict(os.environ, {"HOME": str(home)}):
                    config = str(config_dir / "settings.ukagaka")
                    self.assertEqual(irc.load_narutors(config), ["fromconfig"])
                    self.assertEqual(irc.load_narutors(None), ["fromcwd"])
                    (work / ".narutors").unlink()
                    self.assertEqual(irc.load_narutors(None), ["fromhome"])
                    (home / ".narutors").unlink()
                    with self.assertLogs("irc", level="WARNING") as logs:
                        self.assertEqual(irc.load_narutors(None), [])
                    self.assertTrue(any(".narutors" in message for message in logs.output))
            finally:
                os.chdir(previous)

    def test_narutors_loaded_at_startup_only_when_needed(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / ".narutors").write_text("alice\n", encoding="utf-8")
            previous = os.getcwd()
            os.chdir(work)
            try:
                common = dict(nick="bot", username="test", use_hub=False,
                              hub_url="http://127.0.0.1:1", hub_timeout=1, channel=[])
                rejoin_only = SimpleNamespace(auto=["rejoin"], **common)
                self.assertEqual(irc.IRC(rejoin_only).narutors, [])
                op_retake_only = SimpleNamespace(auto=["op-retake"], **common)
                self.assertEqual(irc.IRC(op_retake_only).narutors, [])
                with_op = SimpleNamespace(auto=["op"], **common)
                self.assertEqual(irc.IRC(with_op).narutors, ["alice"])
            finally:
                os.chdir(previous)

    def test_trusted_matching_folds_with_current_casemapping(self):
        bot, _ = self._auto_bot([], narutors=[r"Alice[\]"])
        self.assertTrue(bot._trusted("alice{|}"))
        self.assertFalse(bot._trusted(r"alice[]"))
        bot.update_state("server", "005", ["bot", "CASEMAPPING=ascii", "supported"])
        self.assertTrue(bot._trusted(r"alice[\]"))
        self.assertFalse(bot._trusted("alice{|}"))

    async def test_hub_unavailable_does_not_stop_irc(self):
        args = SimpleNamespace(nick="bot", username="test", use_hub=True, hub_url="http://127.0.0.1:1", hub_timeout=0.2)
        bot = irc.IRC(args)
        task = asyncio.create_task(bot.event_sender())
        try:
            bot.enqueue_event("alice", "#test", "hello", False)
            with self.assertLogs("irc", level="WARNING"):
                await asyncio.wait_for(bot.events.join(), 2)
            self.assertFalse(task.done())
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task


if __name__ == "__main__":
    unittest.main()
