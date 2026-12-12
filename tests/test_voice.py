import json
import math
import os
import shutil
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

# Tests talk to loopback services directly; environment proxies must not intercept.
urlopen = build_opener(ProxyHandler({})).open

import hub
import sstp
import voice
from common.web_api import enqueue, escape_text, start_text_worker


class VoiceTests(unittest.TestCase):
    def serve(self, server):
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server

    def workers(self, server, module):
        stop, worker = module.start_queues(server)
        self.addCleanup(worker.join)
        self.addCleanup(stop.set)

    def wait_for(self, condition):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.02)
        self.fail("timed out waiting for result")

    def post(self, url, body):
        with urlopen(Request(url, data=json.dumps(body).encode()), timeout=3) as response:
            return response.status

    def test_voice_service_starts_without_sstp_module(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            shutil.copy2(root / "voice.py", target / "voice.py")
            shutil.copytree(root / "common", target / "common",
                            ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copytree(root / "services" / "voice" / "web",
                            target / "services" / "voice" / "web")
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            process = subprocess.Popen(
                [sys.executable, str(target / "voice.py"), "--listen-port", str(port)],
                cwd=target, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            )
            try:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        self.fail(f"voice process exited: {process.stderr.read().decode()}")
                    try:
                        with urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as response:
                            self.assertEqual(json.load(response)["status"], "running")
                        for path, content in (("/_ui.js", b'voice: "text"'),
                                              ("/_ui.css", b":root"),
                                              ("/log.html", b'/_log.js'),
                                              ("/_log.js", b'"use strict"')):
                            with urlopen(f"http://127.0.0.1:{port}{path}", timeout=1) as response:
                                self.assertIn(content, response.read())
                        break
                    except OSError:
                        time.sleep(0.05)
                else:
                    self.fail("voice process did not start")
            finally:
                process.terminate()
                process.wait(timeout=5)
                process.stderr.close()

    def test_hub_to_sstp_and_voice_and_direct_plain_text(self):
        spoken = []
        delivered = []
        played = []

        class Engine(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                if self.path.startswith("/audio_query"):
                    query = parse_qs(urlsplit(self.path).query)
                    spoken.append((int(query["speaker"][0]), query["text"][0]))
                data = b"{}" if self.path.startswith("/audio_query") else b"wave"
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, fmt, *args):
                pass

        class Display(socketserver.BaseRequestHandler):
            def handle(self):
                data = bytearray()
                while b"\r\n\r\n" not in data:
                    data.extend(self.request.recv(4096))
                delivered.append(bytes(data))
                self.request.sendall(b"SSTP/1.1 200 OK\r\n\r\n")

        engine = self.serve(ThreadingHTTPServer(("127.0.0.1", 0), Engine))
        display = self.serve(socketserver.TCPServer(("127.0.0.1", 0), Display))
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        server = ThreadingHTTPServer(("127.0.0.1", 0), voice.Handler)
        for name in ("api", "txt", "wav", "mp3", "done"):
            (root / name).mkdir()
            setattr(server, name, root / name)
        server.file_root, server.file_lock = root, threading.Lock()
        server.engine = f"http://127.0.0.1:{engine.server_address[1]}"
        server.player, server.interval = "fake", 0.02
        server.keep_voice_file, server.convert_to_mp3 = True, True
        server.default_model_id = 108
        server.names = voice.Uuid7()
        encoder = patch.object(voice, "ffmpeg_encoder", return_value=None)
        encoder.start()
        self.addCleanup(encoder.stop)
        play = patch.object(voice, "play_one",
                            side_effect=lambda player, path: played.append(path.read_bytes()) or 0)
        play.start()
        self.addCleanup(play.stop)
        speech_stop = threading.Event()
        server.speech_thread = threading.Thread(target=voice.speech_loop, args=(server, speech_stop))
        server.speech_thread.start()
        self.addCleanup(server.speech_thread.join)
        self.addCleanup(speech_stop.set)
        self.workers(server, voice)
        text_stop, text_thread = start_text_worker(
            server, lambda file, stop: voice.process_text(server, file, stop), voice.LOG)
        self.addCleanup(text_thread.join)
        self.addCleanup(text_stop.set)
        self.serve(server)

        sender = ThreadingHTTPServer(("127.0.0.1", 0), sstp.Handler)
        sender_root = root / "sstp"
        (sender_root / "api").mkdir(parents=True)
        sender.file_root, sender.file_lock = sender_root, threading.Lock()
        sender.target_host, sender.target_port = "127.0.0.1", display.server_address[1]
        sender.sender, sender.charset, sender.timeout = "test", "UTF-8", 2
        sender.use_target = True
        sender.use_hub = False
        sender.hub_url = "http://127.0.0.1:1"
        self.workers(sender, sstp)
        self.serve(sender)

        hub_server = ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler)
        hub_root = root / "hub"
        (hub_root / "api").mkdir(parents=True)
        hub_server.file_root, hub_server.file_lock = hub_root, threading.Lock()
        hub_server.sstp_url = f"http://127.0.0.1:{sender.server_address[1]}"
        hub_server.voice_url = f"http://127.0.0.1:{server.server_address[1]}"
        hub_server.irc_url = "http://127.0.0.1:1"
        hub_server.irc_target = "#test"
        hub_server.timeout = 2
        hub_server.voice_scope_0, hub_server.voice_scope_1 = 108, 3
        hub_server.use_sstp = True
        hub_server.use_voice = True
        hub_server.use_irc = False
        hub_server.forward_private = True
        self.workers(hub_server, hub)
        self.serve(hub_server)

        hub_url = f"http://127.0.0.1:{hub_server.server_address[1]}/v1/events/sstp"
        voice_url = f"http://127.0.0.1:{server.server_address[1]}/v1/send"
        script = r"\0hello\1world\0back\e"
        self.assertEqual(self.post(hub_url, {"sender": "test", "script": script}), 202)
        self.wait_for(lambda: len(played) == 3 and len(delivered) == 1)
        self.assertIn(b"Script: \\0hello\\1world\\0back\\e\r\n", delivered[0])
        self.assertEqual(spoken, [(108, "hello"), (3, "world"), (108, "back")])

        self.assertEqual(self.post(voice_url, {"text": r"\1literal", "model_id": 1}), 202)
        self.wait_for(lambda: len(played) == 4)
        self.assertEqual(spoken[-1], (1, r"\1literal"))
        with self.assertRaises(HTTPError) as error:
            self.post(voice_url, {"text": "invalid", "model_id": True})
        self.assertEqual(error.exception.code, 400)
        error.exception.close()
        (root / "api" / "text.txt").write_text("plain file", encoding="utf-8")
        self.wait_for(lambda: len(played) == 5)
        self.assertEqual(spoken[-1], (108, "plain file"))
        with (root / "api" / "send.txt").open("a", encoding="utf-8") as file:
            file.write(json.dumps({"text": "queued file", "model_id": 1}) + "\n")
        self.wait_for(lambda: len(played) == 6)
        self.assertEqual(spoken[-1], (1, "queued file"))

    def test_failed_sstp_does_not_block_voice(self):
        server = SimpleNamespace(
            timeout=1, use_sstp=True, sstp_url="http://sstp",
            use_voice=True, voice_url="http://voice",
            use_irc=False, irc_url="http://irc", irc_target="#test")
        received = []

        def fake_post(url, body, timeout):
            if url.startswith("http://sstp"):
                raise ConnectionError("unavailable")
            received.append(body)
            return {}

        with patch.object(hub, "post_json", side_effect=fake_post):
            hub.process_sstp_event(server, {"sender": "a", "script": r"\0one\1two\e"})
        self.assertEqual(received, [{"text": "one", "model_id": 108},
                                    {"text": "two", "model_id": 3}])

    def test_failed_voice_does_not_block_sstp(self):
        server = SimpleNamespace(
            timeout=1, use_sstp=True, sstp_url="http://sstp",
            use_voice=True, voice_url="http://voice",
            use_irc=False, irc_url="http://irc", irc_target="#test")
        received = []

        def fake_post(url, body, timeout):
            if url.startswith("http://voice"):
                raise ConnectionError("unavailable")
            received.append(body)
            return {}

        with patch.object(hub, "post_json", side_effect=fake_post):
            hub.process_sstp_event(server, {"sender": "a", "script": r"\0hello\e"})
        self.assertEqual(received, [{"script": r"\0hello\e"}])

    def test_disabled_voice_sends_only_sstp(self):
        server = SimpleNamespace(
            timeout=1, use_sstp=True, sstp_url="http://sstp",
            use_voice=False, voice_url="http://voice",
            use_irc=False, irc_url="http://irc", irc_target="#test")
        with patch.object(hub, "post_json", return_value={}) as send:
            hub.process_sstp_event(server, {"sender": "a", "script": r"\0hello\e"})
        self.assertEqual([call.args[0] for call in send.call_args_list],
                         ["http://sstp/v1/send"])

    def test_voice_only_does_not_send_to_sstp(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "api").mkdir()
            server = SimpleNamespace(file_root=root, file_lock=threading.Lock(),
                                     timeout=1, use_sstp=False, sstp_url="http://sstp",
                                     use_voice=True, voice_url="http://voice",
                                     use_irc=False, irc_url="http://irc",
                                     irc_target="#test", forward_private=True)
            received = []

            def fake_post(url, body, timeout):
                received.append((url, body))
                return {}

            with patch.object(hub, "post_json", side_effect=fake_post):
                stop, workers = hub.start_queues(server)
                try:
                    enqueue(server, "sstp_events.txt",
                            {"sender": "a", "script": r"\0hello\e"})
                    self.wait_for(lambda: len(received) == 1)
                    self.assertEqual(received, [("http://voice/v1/send",
                                                 {"text": "hello", "model_id": 108})])
                finally:
                    stop.set()
                    workers.join()

    def test_model_id_accepts_every_style_id_directly_and_segments_h_tag(self):
        for good in (0, 1, 42, 128):
            with self.subTest(good=good):
                self.assertIsNone(voice.validate_body({"text": "x", "model_id": good}))
        for bad in (-1, True, "42"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                voice.validate_body({"text": "x", "model_id": bad})
        with self.assertRaises(ValueError):
            voice.validate_body({"text": "x", "scope": 0})
        self.assertEqual(hub.segments(r"\0a\h[42]b\1c\e"),
                         [(0, "a", False), (42, "b", True), (1, "c", False)])
        self.assertEqual(hub.segments(r"\h[0]a\e"), [(0, "a", True)])
        self.assertEqual(hub.segments(r"\0a\e"), [(0, "a", False)])
        self.assertEqual(hub.segments(r"\h[1]a\e"), [(1, "a", True)])
        self.assertEqual(hub.segments(r"\1a\e"), [(1, "a", False)])
        with tempfile.TemporaryDirectory() as directory:
            txt = Path(directory) / "txt"
            txt.mkdir()
            server = SimpleNamespace(
                txt=txt, names=voice.Uuid7(),
                speech_thread=SimpleNamespace(is_alive=lambda: True))
            for model_id in (0, 1, 42, 128):
                voice.process_send(server, {"text": "hello", "model_id": model_id})
            suffixes = {path.name.rsplit("_", 1)[-1] for path in txt.iterdir()}
            self.assertEqual(suffixes, {"0.txt", "1.txt", "42.txt", "128.txt"})

    def test_hub_maps_scopes_but_sends_h_tag_ids_directly(self):
        server = SimpleNamespace(
            timeout=1, use_sstp=False, sstp_url="http://sstp",
            use_voice=True, voice_url="http://voice",
            use_irc=False, irc_url="http://irc", irc_target="#test",
            voice_scope_0=42, voice_scope_1=43)
        received = []

        def fake_post(url, body, timeout):
            received.append(body)
            return {}

        with patch.object(hub, "post_json", side_effect=fake_post):
            hub.process_sstp_event(
                server,
                {"sender": "a",
                 "script": r"\h[0]zero\h[1]one\0scopezero\1scopeone\h[128]big\e"})
        self.assertEqual(received, [{"text": "zero", "model_id": 0},
                                    {"text": "one", "model_id": 1},
                                    {"text": "scopezero", "model_id": 42},
                                    {"text": "scopeone", "model_id": 43},
                                    {"text": "big", "model_id": 128}])

    def test_synthesize_caps_engine_responses_and_playone_uses_timeout(self):
        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, size=-1):
                return b"12345"

        with patch.object(voice, "urlopen", return_value=FakeResponse()):
            with self.assertRaises(ValueError):
                voice.synthesize("http://engine", 3, "text", max_bytes=4)
        with patch.object(voice.subprocess, "run",
                          return_value=SimpleNamespace(returncode=0)) as run:
            self.assertEqual(voice.play_one("player", Path("x.wav")), 0)
            self.assertEqual(run.call_args.kwargs["timeout"], voice.PLAYER_TIMEOUT)

    def test_convert_warns_about_nonconforming_txt_names(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            for name in ("txt", "wav", "mp3", "done"):
                (base / name).mkdir()
            (base / "txt" / "memo-warn-check.txt").write_text("memo", encoding="utf-8")
            with self.assertLogs("voice.system", level="WARNING") as logs:
                self.assertTrue(voice.convert("http://engine", base / "txt", base / "wav",
                                              base / "mp3", base / "done", None))
            self.assertTrue(any("memo-warn-check.txt" in line for line in logs.output))
            self.assertTrue((base / "txt" / "memo-warn-check.txt").exists())

    def test_sakura_script_segments_preserve_escaped_text_and_scopes(self):
        script = r"\0こんにちは\s[10]\\\%\1世界\w3\0終わり\e"
        self.assertEqual(hub.segments(script), [(0, "こんにちは\\%", False),
                                                 (1, "世界", False), (0, "終わり", False)])

    def test_segments_preserve_words_after_escaped_newlines(self):
        for text in ("line1\nline2 second", "hello\nworld again",
                     "日本語\nEnglish words", "\nleading", "a\n\nb",
                     "line\n[foo] bar"):
            script = r"\0" + escape_text(text) + r"\e"
            self.assertEqual(hub.segments(script), [(0, text, False)], text)
        # Other SakuraScript tags are still skipped for voice.
        self.assertEqual(hub.segments(r"\0hello\s[10] world\e"),
                         [(0, "hello world", False)])

    def test_speech_split_uses_natural_boundaries_and_limits_long_text(self):
        text = "短い文。次の文。" + "あ" * 50 + "、" + "い" * 80 + "。"
        parts = voice.split_sentences(text)
        self.assertEqual("".join(parts), text)
        self.assertTrue(all(0 < len(part) <= 100 for part in parts))
        self.assertTrue(parts[0].startswith("短い文。次の文。"))
        self.assertTrue(parts[0].endswith("、"))
        self.assertEqual([len(part) for part in voice.split_sentences("あ" * 205)],
                         [100, 100, 5])
        url = "https://example.com/" + "x" * 55
        parts = voice.split_sentences("前" * 40 + " " + url + " 終わり")
        self.assertEqual(sum(url in part for part in parts), 1)
        self.assertTrue(all(len(part) <= 100 for part in parts))
        decimal = "数値は3.14です。" + "あ" * 70
        self.assertNotEqual(voice.split_sentences(decimal)[0], "数値は3.")

    def test_synthesis_failure_retains_text_without_partial_audio(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            txt, wav, mp3, done = (root / name for name in ("txt", "wav", "mp3", "done"))
            for path in (txt, wav, mp3, done):
                path.mkdir()
            text = txt / "test_3.txt"
            text.write_text("あ" * 60 + "。" + "い" * 60 + "。", encoding="utf-8")
            with patch.object(voice, "synthesize", side_effect=[b"wave", RuntimeError("unavailable")]):
                with self.assertLogs("voice.client", level="WARNING"):
                    self.assertFalse(voice.convert("http://engine", txt, wav, mp3, done, "ffmpeg"))
            self.assertTrue(text.exists())
            self.assertEqual(list(wav.iterdir()), [])
            with patch.object(voice, "synthesize", return_value=b"wave"):
                self.assertTrue(voice.convert("http://engine", txt, wav, mp3, done, "ffmpeg"))
            self.assertEqual(sorted(path.name for path in wav.glob("*.wav")),
                             ["test_3_000001.wav", "test_3_000002.wav"])
            self.assertTrue((mp3 / text.name).exists())
            self.assertEqual(json.loads((mp3 / ".test_3.segments.json").read_text()), {"segments": 2})

    def test_existing_segment_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            txt, wav, mp3, done = (root / name for name in ("txt", "wav", "mp3", "done"))
            for path in (txt, wav, mp3, done):
                path.mkdir()
            text = txt / "test_3.txt"
            text.write_text("hello", encoding="utf-8")
            existing = wav / "test_3_000001.wav"
            existing.write_bytes(b"existing")
            with patch.object(voice, "synthesize", return_value=b"new"), \
                 self.assertLogs("voice.client", level="ERROR"):
                self.assertFalse(voice.convert("http://engine", txt, wav, mp3, done, "ffmpeg"))
            self.assertEqual(existing.read_bytes(), b"existing")
            self.assertTrue(text.exists())
            self.assertEqual(list(mp3.iterdir()), [])

    def test_interrupted_publication_recovers_without_partial_playback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            txt, wav, mp3, done = (root / name for name in ("txt", "wav", "mp3", "done"))
            for path in (txt, wav, mp3, done):
                path.mkdir()
            (txt / "test_3.txt").write_text("あ" * 60 + "。" + "い" * 60 + "。", encoding="utf-8")
            original = voice.link_once

            def interrupted(source, destination):
                if destination == wav / "test_3_000002.wav":
                    raise OSError("interrupted")
                original(source, destination)

            with patch.object(voice, "synthesize", return_value=b"wave"), \
                 patch.object(voice, "link_once", side_effect=interrupted):
                with self.assertRaisesRegex(OSError, "interrupted"):
                    voice.convert("http://engine", txt, wav, mp3, done, "ffmpeg")
            self.assertTrue((mp3 / "test_3.txt").exists())
            self.assertTrue((wav / "test_3_000001.wav").exists())
            self.assertFalse((wav / "test_3_000002.wav").exists())
            voice.recover_jobs(txt, wav, mp3, done)
            self.assertEqual(sorted(path.name for path in wav.iterdir()),
                             ["test_3_000001.wav", "test_3_000002.wav"])
            self.assertEqual(json.loads((mp3 / ".test_3.segments.json").read_text()), {"segments": 2})

    def test_incomplete_synthesis_retries_original_text(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            txt, wav, mp3, done = (root / name for name in ("txt", "wav", "mp3", "done"))
            for path in (txt, wav, mp3, done):
                path.mkdir()
            source = txt / "test_3.txt"
            source.write_text("original", encoding="utf-8")
            stage = wav / ".job-interrupted"
            stage.mkdir()
            (stage / "job.json").write_text('{"text": "test_3.txt", "destination": "mp3"}')
            (stage / "test_3_000001.wav").write_bytes(b"partial")
            with self.assertLogs("voice.system", level="WARNING"):
                voice.recover_jobs(txt, wav, mp3, done)
            self.assertEqual(source.read_text(encoding="utf-8"), "original")
            self.assertFalse(stage.exists())
            with patch.object(voice, "synthesize", return_value=b"complete"):
                self.assertTrue(voice.convert("http://engine", txt, wav, mp3, done, "ffmpeg"))
            self.assertEqual((wav / "test_3_000001.wav").read_bytes(), b"complete")

    def test_temporary_text_and_audio_are_not_processed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            txt, wav, mp3, done = (root / name for name in ("txt", "wav", "mp3", "done"))
            for path in (txt, wav, mp3, done):
                path.mkdir()
            temporary_text = txt / ".tmp-test_3.txt"
            temporary_wav = wav / ".tmp-sample.wav"
            temporary_text.write_text("partial", encoding="utf-8")
            temporary_wav.write_bytes(b"partial")
            with patch.object(voice, "synthesize") as synthesize, \
                 patch.object(voice, "play_one") as player:
                self.assertTrue(voice.convert("http://engine", txt, wav, mp3, done, None))
                self.assertTrue(voice.play(wav, mp3, done, "player", None))
            synthesize.assert_not_called()
            player.assert_not_called()
            self.assertTrue(temporary_text.exists())
            self.assertTrue(temporary_wav.exists())

    def test_playback_failure_retains_audio(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wav, mp3, done = (root / name for name in ("wav", "mp3", "done"))
            for path in (wav, mp3, done):
                path.mkdir()
            audio = wav / "test.wav"
            audio.write_bytes(b"wave")
            with patch.object(voice, "play_one", side_effect=PermissionError("unavailable")):
                with self.assertLogs("voice.client", level="ERROR"):
                    self.assertFalse(voice.play(wav, mp3, done, "player", None))
            self.assertTrue(audio.exists())
            self.assertEqual(list(done.iterdir()), [])

    def test_no_encoder_routes_text_and_played_wav_to_done(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            txt, wav, mp3, done = (root / name for name in ("txt", "wav", "mp3", "done"))
            for path in (txt, wav, mp3, done):
                path.mkdir()
            (txt / "test_3.txt").write_text("hello", encoding="utf-8")
            with patch.object(voice.shutil, "which", return_value=None), \
                 self.assertLogs("voice.client", level="WARNING"):
                ffmpeg = voice.ffmpeg_encoder()
            with patch.object(voice, "synthesize", return_value=b"wave"), \
                 patch.object(voice, "play_one", return_value=0):
                self.assertTrue(voice.convert("http://engine", txt, wav, mp3, done, ffmpeg))
                self.assertTrue((done / "test_3.txt").exists())
                self.assertTrue(voice.play(wav, mp3, done, "player", ffmpeg))
            self.assertEqual((done / "test_3_000001.wav").read_bytes(), b"wave")
            self.assertEqual(list(mp3.iterdir()), [])
            self.assertFalse((done / ".test_3.segments.json").exists())

    def test_unsupported_mp3_encoder_falls_back_to_done(self):
        result = subprocess.CompletedProcess([], 0, "encoders without mp3", "")
        with patch.object(voice.shutil, "which", return_value="ffmpeg"), \
             patch.object(voice.subprocess, "run", return_value=result), \
             self.assertLogs("voice.client", level="WARNING"):
            self.assertIsNone(voice.ffmpeg_encoder())

    def test_interrupted_played_file_move_does_not_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wav, mp3, done = (root / name for name in ("wav", "mp3", "done"))
            for path in (wav, mp3, done):
                path.mkdir()
            (done / ".test_3.segments.json").write_text('{"segments": 1}', encoding="utf-8")
            (done / "test_3.txt").write_text("text", encoding="utf-8")
            source = wav / "test_3_000001.wav"
            source.write_bytes(b"already played")
            os.link(source, done / source.name)
            with patch.object(voice, "play_one") as player:
                self.assertTrue(voice.play(wav, mp3, done, "player", None))
            player.assert_not_called()
            self.assertFalse(source.exists())
            self.assertEqual((done / source.name).read_bytes(), b"already played")
            self.assertFalse((done / ".test_3.segments.json").exists())

    def test_ffmpeg_failure_keeps_played_wav(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wav, mp3 = (root / name for name in ("wav", "mp3"))
            for path in (wav, mp3):
                path.mkdir()
            (mp3 / "test_3.txt").write_text("text", encoding="utf-8")
            (mp3 / ".test_3.segments.json").write_text('{"segments": 1}', encoding="utf-8")
            audio = mp3 / "test_3_000001.wav"
            with wave.open(str(audio), "wb") as output:
                output.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
                output.writeframes(b"\0" * 100)
            failure = subprocess.CompletedProcess([], 1, "", "encoding failed")
            with patch.object(voice.subprocess, "run", return_value=failure), \
                 self.assertLogs("voice.client", level="WARNING") as logs:
                voice.archive_voice("test_3", wav, mp3, "ffmpeg")
            self.assertIn("encoding failed", "\n".join(logs.output))
            self.assertTrue(audio.exists())
            self.assertFalse((mp3 / "test_3.mp3").exists())

    def test_truncated_wav_is_not_archived_or_deleted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wav, mp3 = (root / name for name in ("wav", "mp3"))
            for path in (wav, mp3):
                path.mkdir()
            (mp3 / "test_3.txt").write_text("text", encoding="utf-8")
            (mp3 / ".test_3.segments.json").write_text('{"segments": 1}', encoding="utf-8")
            audio = mp3 / "test_3_000001.wav"
            with wave.open(str(audio), "wb") as output:
                output.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
                output.writeframes(b"\0" * 100)
            data = bytearray(audio.read_bytes())
            offset = data.index(b"data") + 4
            data[offset:offset + 4] = struct.pack("<I", 400)
            audio.write_bytes(data)
            with patch.object(voice.subprocess, "run") as encoder, \
                 self.assertLogs("voice.client", level="WARNING") as logs:
                voice.archive_voice("test_3", wav, mp3, "ffmpeg")
            self.assertIn("truncated WAV", "\n".join(logs.output))
            encoder.assert_not_called()
            self.assertTrue(audio.exists())
            self.assertFalse((mp3 / "test_3.mp3").exists())

    def test_archive_does_not_remove_audio_changed_during_encoding(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wav, mp3 = (root / name for name in ("wav", "mp3"))
            for path in (wav, mp3):
                path.mkdir()
            (mp3 / "test_3.txt").write_text("text", encoding="utf-8")
            (mp3 / ".test_3.segments.json").write_text('{"segments": 1}', encoding="utf-8")
            audio = mp3 / "test_3_000001.wav"
            with wave.open(str(audio), "wb") as output:
                output.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
                output.writeframes(b"\0" * 100)

            def encode(command, **kwargs):
                Path(command[-1]).write_bytes(b"mp3")
                audio.write_bytes(b"changed")
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch.object(voice.subprocess, "run", side_effect=encode), \
                 self.assertLogs("voice.client", level="WARNING") as logs:
                voice.archive_voice("test_3", wav, mp3, "ffmpeg")
            self.assertIn("changed during encoding", "\n".join(logs.output))
            self.assertEqual(audio.read_bytes(), b"changed")
            self.assertFalse((mp3 / "test_3.mp3").exists())

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires FFmpeg")
    def test_played_segments_are_archived_as_one_mp3_in_order(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wav, mp3, done = (root / name for name in ("wav", "mp3", "done"))
            for path in (wav, mp3, done):
                path.mkdir()
            (mp3 / "test_108.txt").write_text("text", encoding="utf-8")
            manifest = mp3 / ".test_108.segments.json"
            manifest.write_text('{"segments": 2}', encoding="utf-8")
            for index in (1, 2):
                with wave.open(str(wav / f"test_108_{index:06d}.wav"), "wb") as output:
                    output.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
                    frames = [0 if index == 1 else int(10000 * math.sin(2 * math.pi * 440 * i / 24000))
                              for i in range(12000)]
                    output.writeframes(struct.pack(f"<{len(frames)}h", *frames))
            def playback(player, path):
                self.assertFalse((mp3 / "test_108.mp3").exists())
                if path.name.endswith("000002.wav"):
                    self.assertTrue((mp3 / "test_108_000001.wav").exists())
                return 0

            with patch.object(voice, "play_one", side_effect=playback):
                self.assertTrue(voice.play(wav, mp3, done, "player", shutil.which("ffmpeg")))
            archive = mp3 / "test_108.mp3"
            self.assertTrue(archive.is_file())
            self.assertEqual(list(mp3.glob("*.wav")), [])
            self.assertTrue((mp3 / "test_108.txt").exists())
            self.assertFalse(manifest.exists())
            decoded = subprocess.run(
                ["ffmpeg", "-v", "error", "-i", str(archive), "-f", "s16le", "-"],
                check=True, capture_output=True,
            ).stdout
            samples = struct.unpack(f"<{len(decoded) // 2}h", decoded)
            self.assertGreaterEqual(len(samples), 24000)
            self.assertLess(max(abs(value) for value in samples[2400:7200]), 100)
            self.assertGreater(max(abs(value) for value in samples[16800:21600]), 1000)

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires FFmpeg")
    def test_restart_finishes_interrupted_archive_without_losing_wav(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wav, mp3 = (root / name for name in ("wav", "mp3"))
            for path in (wav, mp3):
                path.mkdir()
            (mp3 / "test_3.txt").write_text("text", encoding="utf-8")
            (mp3 / ".test_3.segments.json").write_text('{"segments": 2}', encoding="utf-8")
            for index in (1, 2):
                with wave.open(str(mp3 / f"test_3_{index:06d}.wav"), "wb") as output:
                    output.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
                    output.writeframes(b"\0" * 4800)
            second = mp3 / "test_3_000002.wav"
            original = Path.unlink

            def interrupted(path, *args, **kwargs):
                if path == second:
                    raise OSError("interrupted")
                return original(path, *args, **kwargs)

            with patch.object(Path, "unlink", autospec=True, side_effect=interrupted), \
                 self.assertLogs("voice.client", level="WARNING"):
                voice.archive_voice("test_3", wav, mp3, shutil.which("ffmpeg"))
            self.assertTrue((mp3 / "test_3.mp3").is_file())
            self.assertTrue(second.is_file())
            self.assertTrue(list(mp3.glob(".archive-*")))
            voice.recover_archives(mp3)
            self.assertFalse(second.exists())
            self.assertFalse(list(mp3.glob(".archive-*")))
            self.assertFalse((mp3 / ".test_3.segments.json").exists())

    def test_failed_voice_does_not_block_sstp_delivery(self):
        server = SimpleNamespace(
            timeout=1, use_sstp=True, sstp_url="http://sstp",
            use_voice=True, voice_url="http://voice",
            use_irc=False, irc_url="http://irc", irc_target="#test")
        received = []

        def fake_post(url, body, timeout):
            if url.startswith("http://voice"):
                raise ConnectionError("unavailable")
            received.append(body["script"])
            return {}

        with patch.object(hub, "post_json", side_effect=fake_post):
            hub.process_sstp_event(server, {"sender": "a", "script": r"\0one\e"})
            hub.process_sstp_event(server, {"sender": "a", "script": r"\1two\e"})
        self.assertEqual(received, [r"\0one\e", r"\1two\e"])

if __name__ == "__main__":
    unittest.main()
