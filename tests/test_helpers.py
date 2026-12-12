import contextlib
import importlib.util
import io
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / "helper" / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sample = load("voice_sample", "voice-sample.py")
engine = load("start_engine", "start-engine.py")
delete_voice = load("delete_voice", "delete-voice.py")
check = load("check", "check.py")
open_pages = load("open_pages", "open-pages.py")
stop_services = load("stop_services", "stop-services.py")


class HelperTests(unittest.TestCase):
    def test_helper_scripts_declare_python_311_in_pep723_blocks(self):
        for file in ("start-engine.py", "voice-sample.py", "delete-voice.py",
                     "check.py", "stop-services.py", "open-pages.py"):
            with self.subTest(file=file):
                head = "\n".join(
                    (ROOT / "helper" / file).read_text(encoding="utf-8").splitlines()[:6])
                self.assertIn("# /// script", head)
                self.assertIn('# requires-python = ">=3.11"', head)
                self.assertIn("# dependencies = []", head)

    def test_config_preparation_batch_offers_both_scenes(self):
        batch = (ROOT / "helper" / "windows" / "設定ファイルを用意する.bat").read_text(
            encoding="utf-8")
        self.assertIn("sample-local", batch)
        self.assertIn("sample-lan", batch)
        self.assertIn('set "SRC=sample-local.ukagaka"', batch)
        self.assertIn('set "SRC=sample-lan.ukagaka"', batch)
        self.assertTrue((ROOT / "sample-local.ukagaka").is_file())
        self.assertTrue((ROOT / "sample-lan.ukagaka").is_file())

    def test_overall_admin_batch_avoids_japanese_path_literal(self):
        batch = ROOT / "helper" / "windows" / "全体管理画面を開く.bat"
        data = batch.read_bytes()
        self.assertTrue(all(byte < 128 for byte in data))
        self.assertIn(b"\r\n", data)
        self.assertEqual(data.count(b"\n"), data.count(b"\r\n"))
        text = data.decode("ascii")
        self.assertIn("*.html", text)
        self.assertIn("pause", text)
        self.assertTrue((ROOT / "helper" / "全体管理画面.html").is_file())

    def test_management_pages_put_public_entrances_on_top(self):
        sstp_page = (ROOT / "services" / "sstp" / "web" / "index.html").read_text(
            encoding="utf-8")
        self.assertIn("POST /v1/events", sstp_page)
        self.assertIn('id="send-sender"', sstp_page)
        self.assertIn('id="send-value"', sstp_page)
        self.assertNotIn("平文ファイルを投入する（互換・制限環境用）", sstp_page)
        hub_page = (ROOT / "services" / "hub" / "web" / "index.html").read_text(
            encoding="utf-8")
        self.assertIn('id="sstp-event"', hub_page)
        self.assertIn('id="sstp-event-value"', hub_page)
        ui = (ROOT / "common" / "web_ui.js").read_text(encoding="utf-8")
        self.assertIn('"/v1/events"', ui)
        self.assertIn('"/v1/events/sstp"', ui)
        self.assertNotIn("通常は上のAPI送信が正経路で、ここへのJSON追記は互換", ui)

    def test_sstp_page_states_that_voice_requires_hub(self):
        page = (ROOT / "services" / "sstp" / "web" / "index.html").read_text(
            encoding="utf-8")
        self.assertIn("ゴースト送信先だけに送ります", page)
        self.assertIn("VOICE担当とIRC担当には届きません", page)
        self.assertNotIn("通常の送信はこのAPIが正経路です", page)

    @unittest.skipIf(os.name == "nt", "requires Linux or WSL")
    def test_linux_launcher_stops_all_services_on_interrupt_or_failure(self):
        for failure in (False, True):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "helper").mkdir()
                shutil.copy2(ROOT / "helper" / "start-services.sh", root / "helper")
                shutil.copytree(ROOT / "common", root / "common",
                                ignore=shutil.ignore_patterns("__pycache__"))
                uv = root / "uv"
                uv.write_text(f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(sys.executable)}\n",
                              encoding="utf-8")
                uv.chmod(0o755)
                for name in ("irc", "hub", "sstp", "voice"):
                    (root / f"{name}.py").write_text(
                        "from pathlib import Path\n"
                        "import sys, time\n"
                        "assert sys.argv[1:] == ['--replace'], sys.argv\n"
                        f"Path('{name}.started').touch()\n"
                        "try:\n"
                        "    while not Path('fail').exists():\n"
                        "        time.sleep(0.02)\n"
                        + ("    sys.exit(7)\n" if name == "irc" else
                           "    while True:\n        time.sleep(0.02)\n")
                        + "finally:\n"
                        f"    Path('{name}.stopped').touch()\n",
                        encoding="utf-8",
                    )
                env = {**os.environ, "PATH": str(root) + os.pathsep + os.environ["PATH"]}
                process = subprocess.Popen(
                    ["bash", str(root / "helper" / "start-services.sh")],
                    cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    start_new_session=True,
                )
                try:
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline and process.poll() is None:
                        if all((root / f"{name}.started").exists()
                               for name in ("irc", "hub", "sstp", "voice")):
                            break
                        time.sleep(0.02)
                    else:
                        self.fail("services did not start")
                    if failure:
                        (root / "fail").touch()
                    else:
                        process.send_signal(signal.SIGINT)
                    stdout, stderr = process.communicate(timeout=10)
                    self.assertEqual(process.returncode, 7 if failure else 130,
                                     (stdout + stderr).decode(errors="replace"))
                    self.assertTrue(all((root / f"{name}.stopped").exists()
                                        for name in ("irc", "hub", "sstp", "voice")))
                finally:
                    if process.poll() is None:
                        process.terminate()
                        process.communicate(timeout=10)

    def test_delete_voice_confirms_and_deletes_only_played_wav(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "helper").mkdir()
            script = root / "helper" / "delete-voice.py"
            shutil.copy2(ROOT / "helper" / "delete-voice.py", script)
            shutil.copy2(ROOT / "voice.py", root / "voice.py")
            shutil.copytree(ROOT / "common", root / "common")
            done = root / "services" / "voice" / "done"
            queue = done.parent / "wav"
            mp3 = done.parent / "mp3"
            done.mkdir(parents=True)
            queue.mkdir()
            mp3.mkdir()
            (done / "first.wav").write_bytes(b"abc")
            (done / "second.wav").write_bytes(b"12345")
            (mp3 / "third.mp3").write_bytes(b"mp3")
            (mp3 / "pending_3_000001.wav").write_bytes(b"pending")
            (mp3 / "pending_3.mp3").write_bytes(b"pending")
            (mp3 / ".pending_3.segments.json").write_text('{"segments": 1}')
            (done / "playing_3_000001.wav").write_bytes(b"playing")
            (done / ".playing_3.segments.json").write_text('{"segments": 2}')
            (done / "keep.txt").write_text("keep", encoding="utf-8")
            (done / "nested.wav").mkdir()
            (queue / "pending.wav").write_bytes(b"pending")
            if os.name != "nt":
                (done / "link.wav").symlink_to(queue / "pending.wav")

            def run(answer):
                return subprocess.run(
                    [sys.executable, str(script)], cwd=root, input=answer,
                    capture_output=True, text=True, timeout=10,
                )

            cancelled = run("n\n")
            self.assertEqual(cancelled.returncode, 0, cancelled.stderr)
            self.assertIn("Played audio files: 3 (11 bytes)", cancelled.stdout)
            self.assertTrue((done / "first.wav").exists())
            deleted = run("yes\n")
            self.assertEqual(deleted.returncode, 0, deleted.stderr)
            self.assertIn("Deleted 3 file(s); 0 failed.", deleted.stdout)
            self.assertFalse((done / "first.wav").exists())
            self.assertFalse((done / "second.wav").exists())
            self.assertFalse((mp3 / "third.mp3").exists())
            self.assertTrue((mp3 / "pending_3_000001.wav").exists())
            self.assertTrue((mp3 / "pending_3.mp3").exists())
            self.assertTrue((done / "playing_3_000001.wav").exists())
            self.assertTrue((done / "keep.txt").exists())
            self.assertTrue((done / "nested.wav").is_dir())
            self.assertEqual((queue / "pending.wav").read_bytes(), b"pending")
            if os.name != "nt":
                self.assertTrue((done / "link.wav").is_symlink())

    def test_delete_voice_preserves_changed_and_new_files(self):
        with tempfile.TemporaryDirectory() as directory:
            done = Path(directory) / "services" / "voice" / "done"
            done.mkdir(parents=True)
            mp3 = done.parent / "mp3"
            mp3.mkdir()
            changed = done / "changed.wav"
            changed.write_bytes(b"old")

            def confirm(prompt):
                changed.write_bytes(b"changed")
                (done / "new.wav").write_bytes(b"new")
                return "y"

            errors = io.StringIO()
            with patch.object(delete_voice, "DONE_DIR", done), \
                 patch.object(delete_voice, "MP3_DIR", mp3), \
                 patch.object(sys, "argv", ["delete-voice.py"]), \
                 patch("builtins.input", side_effect=confirm), \
                 contextlib.redirect_stdout(io.StringIO()), \
                 contextlib.redirect_stderr(errors):
                self.assertEqual(delete_voice.main(), 1)
            self.assertIn("file changed since confirmation", errors.getvalue())
            self.assertEqual(changed.read_bytes(), b"changed")
            self.assertEqual((done / "new.wav").read_bytes(), b"new")

    def test_delete_voice_creates_missing_directories(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(delete_voice, "DONE_DIR", Path(directory) / "voice" / "done"), \
             patch.object(delete_voice, "MP3_DIR", Path(directory) / "voice" / "mp3"), \
             patch.object(sys, "argv", ["delete-voice.py"]), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(delete_voice.main(), 0)
            self.assertTrue(delete_voice.DONE_DIR.is_dir())
            self.assertTrue(delete_voice.MP3_DIR.is_dir())
        self.assertIn("Played audio files: 0", output.getvalue())

    @unittest.skipUnless(os.name == "nt", "requires Windows cmd")
    def test_voice_helper_batch_launchers_choose_runtime_and_report_failure(self):
        for batch, script in (("サンプルボイスの生成.bat", "voice-sample.py"),
                              ("保存されたボイスを削除.bat", "delete-voice.py")):
            for runtime, code in (("uv", 0), ("uv", 7), ("py", 0), ("py", 7)):
                with self.subTest(batch=batch, runtime=runtime, code=code), \
                     tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    (root / "helper" / "windows").mkdir(parents=True)
                    batch_path = root / "helper" / "windows" / batch
                    shutil.copy2(ROOT / "helper" / "windows" / batch, batch_path)
                    (root / "py.cmd").write_text(
                        '@echo off\r\nif "%~1"=="-c" exit /b 0\r\n'
                        'echo py %* > invoked.txt\r\nexit /b %TEST_EXIT%\r\n', encoding="ascii")
                    if runtime == "uv":
                        (root / "uv.cmd").write_text(
                            '@echo off\r\necho uv %* > invoked.txt\r\n'
                            'exit /b %TEST_EXIT%\r\n', encoding="ascii")
                    env = {**os.environ, "USERPROFILE": str(root), "TEST_EXIT": str(code),
                           "PATH": str(root) + os.pathsep + str(Path(os.environ["SystemRoot"]) / "System32")}
                    result = subprocess.run(
                        ["cmd.exe", "/c", str(batch_path)], cwd=root, env=env,
                        input="\n", capture_output=True, text=True, timeout=15,
                    )
                    self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                    invoked = (root / "invoked.txt").read_text(encoding="ascii")
                    self.assertTrue(invoked.startswith(runtime + " "))
                    self.assertIn("helper\\" + script, invoked)
                    if code:
                        self.assertIn("failed", result.stdout)

    @unittest.skipUnless(os.name == "nt", "requires Windows cmd")
    def test_voice_helper_batch_rejects_unavailable_python(self):
        for batch in ("サンプルボイスの生成.bat", "保存されたボイスを削除.bat"):
            with self.subTest(batch=batch), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "helper" / "windows").mkdir(parents=True)
                batch_path = root / "helper" / "windows" / batch
                shutil.copy2(ROOT / "helper" / "windows" / batch, batch_path)
                (root / "py.cmd").write_text("@echo off\r\nexit /b 1\r\n", encoding="ascii")
                env = {**os.environ, "USERPROFILE": str(root),
                       "PATH": str(root) + os.pathsep + str(Path(os.environ["SystemRoot"]) / "System32")}
                result = subprocess.run(
                    ["cmd.exe", "/c", str(batch_path)], cwd=root, env=env,
                    input="\n", capture_output=True, text=True, timeout=15,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Python 3.11 or newer is required", result.stdout)

    @unittest.skipUnless(os.name == "nt", "requires Windows cmd")
    def test_python_batch_launchers_check_version_before_starting(self):
        batches = ("単一Windowで開く.bat", "複数Windowで開く.bat")
        for batch in batches:
            with self.subTest(batch=batch), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "helper" / "windows").mkdir(parents=True)
                batch_path = root / "helper" / "windows" / "start.bat"
                shutil.copy2(ROOT / "helper" / "windows" / batch, batch_path)
                (root / "py.cmd").write_text("@echo off\r\nexit /b 1\r\n", encoding="ascii")
                # PATH without uv so the unified BAT takes the py branch.
                env = {**os.environ,
                       "PATH": str(root) + os.pathsep
                       + str(Path(os.environ["SystemRoot"]) / "System32"),
                       "PYTHON": "should-not-be-used"}
                result = subprocess.run(
                    ["cmd.exe", "/c", str(batch_path)],
                    cwd=root, env=env, input="\n", capture_output=True, text=True, timeout=10,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Python 3.11 or newer is required", result.stdout, result.stderr)
                self.assertFalse((root / "services").exists())

    @unittest.skipUnless(os.name == "nt", "requires Windows cmd")
    def test_single_window_python_batch_launches_all_services(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "helper" / "windows").mkdir(parents=True)
            name = "単一Windowで開く.bat"
            batch_path = root / "helper" / "windows" / "start.bat"
            shutil.copy2(ROOT / "helper" / "windows" / name, batch_path)
            (root / "py.cmd").write_text(
                f'@echo off\r\n"{sys.executable}" %*\r\n', encoding="utf-8"
            )
            (root / "helper" / "start-engine.py").write_text("", encoding="utf-8")
            for service in ("irc", "hub", "sstp", "voice"):
                (root / f"{service}.py").write_text(
                    f"from pathlib import Path\nPath('{service}.started').touch()\n",
                    encoding="utf-8",
                )
            env = {**os.environ,
                   "PATH": str(root) + os.pathsep
                   + str(Path(os.environ["SystemRoot"]) / "System32")}
            result = subprocess.run(
                ["cmd.exe", "/c", str(batch_path)],
                cwd=root, env=env, input="\n", capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if all((root / f"{service}.started").exists()
                       for service in ("irc", "hub", "sstp", "voice")):
                    break
                time.sleep(0.05)
            for service in ("irc", "hub", "sstp", "voice"):
                self.assertTrue((root / f"{service}.started").exists(), service)

    def test_voice_sample_queues_texts_from_speakers(self):
        requests = []

        class FakeEngine(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                data = json.dumps([
                    {"name": "話者/一", "styles": [
                        {"name": "other", "id": 2}, {"name": "ノーマル", "id": 3},
                    ]},
                ], ensure_ascii=False).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeEngine)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                with patch.object(sample, "ROOT", root), \
                     patch.object(sys, "argv", [
                         "voice-sample.py", "--engine",
                         f"http://127.0.0.1:{server.server_address[1]}/",
                     ]), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(sample.main(), 0)
                queue = root / "services" / "voice" / "txt"
                files = list(queue.iterdir())
                self.assertEqual([path.name for path in files], ["001_話者_一_ノーマル_3.txt"])
                self.assertEqual(files[0].read_text(encoding="utf-8"),
                                 "001番、話者/一、ノーマル、モデル番号3です。")
                self.assertEqual(requests, ["/speakers"])
                requests.clear()
                custom = root / "custom"
                with patch.object(sys, "argv", [
                    "voice-sample.py", "--engine",
                    f"http://127.0.0.1:{server.server_address[1]}",
                    "--out", str(custom), "--all-styles",
                ]), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(sample.main(), 0)
                self.assertEqual(sorted(path.name for path in custom.iterdir()),
                                 ["001_話者_一_other_2.txt", "002_話者_一_ノーマル_3.txt"])
                self.assertEqual(requests, ["/speakers"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_voice_sample_rejects_existing_queue_or_archive_without_overwriting(self):
        speakers = [{"name": "話者", "styles": [{"name": "ノーマル", "id": 3}]}]
        for folder, filename in (("txt", "001_話者_ノーマル_3.txt"),
                                 ("mp3", "001_話者_ノーマル_3.mp3"),
                                 ("done", "001_話者_ノーマル_3_000002.wav")):
            with self.subTest(folder=folder), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                existing = root / "services" / "voice" / folder / filename
                existing.parent.mkdir(parents=True)
                existing.write_bytes(b"keep")
                with patch.object(sample, "ROOT", root), \
                     patch.object(sample, "get_speakers", return_value=speakers), \
                     patch.object(sys, "argv", ["voice-sample.py"]), \
                     contextlib.redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(sample.main(), 1)
                self.assertIn("already exists", errors.getvalue())
                self.assertEqual(existing.read_bytes(), b"keep")
                if folder != "txt":
                    self.assertEqual(list((root / "services" / "voice" / "txt").iterdir()), [])

    def test_voice_sample_rejects_more_than_999_entries(self):
        speakers = [{"name": "話者", "styles": [
            {"name": str(index), "id": index} for index in range(1000)
        ]}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(sample, "ROOT", root), \
                 patch.object(sample, "get_speakers", return_value=speakers), \
                 patch.object(sys, "argv", ["voice-sample.py", "--all-styles"]), \
                 contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(sample.main(), 1)
            self.assertIn("999", errors.getvalue())
            self.assertEqual(list((root / "services" / "voice" / "txt").iterdir()), [])

    def test_voice_sample_publish_collision_cleans_temporary_file(self):
        speakers = [{"name": "話者", "styles": [{"name": "普通", "id": 3}]}]

        def collide(source, destination):
            Path(destination).write_text("existing", encoding="utf-8")
            raise FileExistsError("already exists")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(sample, "ROOT", root), \
                 patch.object(sample, "get_speakers", return_value=speakers), \
                 patch.object(sample.os, "link", side_effect=collide), \
                 patch.object(sys, "argv", ["voice-sample.py"]), \
                 contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(sample.main(), 1)
            queue = root / "services" / "voice" / "txt"
            self.assertEqual([path.name for path in queue.iterdir()], ["001_話者_普通_3.txt"])
            self.assertEqual((queue / "001_話者_普通_3.txt").read_text(encoding="utf-8"),
                             "existing")
            self.assertIn("already exists", errors.getvalue())

    def test_voice_sample_follows_normal_mp3_route(self):
        import voice

        speakers = [{"name": "話者", "styles": [{"name": "普通", "id": 3}]}]
        audio = io.BytesIO()
        with wave.open(audio, "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(24000)
            output.writeframes(b"\0\0" * 100)

        def encode(command, **kwargs):
            Path(command[-1]).write_bytes(b"encoded")
            return subprocess.CompletedProcess(command, 0, "", "")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / "services" / "voice"
            for folder in ("wav", "mp3", "done"):
                (base / folder).mkdir(parents=True)
            with patch.object(sample, "ROOT", root), \
                 patch.object(sample, "get_speakers", return_value=speakers), \
                 patch.object(sys, "argv", ["voice-sample.py"]), \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(sample.main(), 0)
            with patch.object(voice, "synthesize", return_value=audio.getvalue()) as synthesize, \
                 patch.object(voice, "play_one", return_value=0), \
                 patch.object(voice.subprocess, "run", side_effect=encode):
                self.assertTrue(voice.convert("engine", base / "txt", base / "wav",
                                                 base / "mp3", base / "done", "ffmpeg"))
                self.assertEqual(synthesize.call_args.args[1], 3)
                self.assertTrue(voice.play(base / "wav", base / "mp3", base / "done",
                                              "player", "ffmpeg"))
            self.assertEqual((base / "mp3" / "001_話者_普通_3.mp3").read_bytes(), b"encoded")
            self.assertTrue((base / "mp3" / "001_話者_普通_3.txt").exists())
            self.assertEqual(list((base / "wav").iterdir()), [])
            self.assertEqual(list((base / "done").iterdir()), [])

    def test_engine_reuses_running_or_rejects_ambiguous_install(self):
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(engine, "engine_ready", return_value=True), \
             patch.object(engine.subprocess, "Popen") as start, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(engine.main([]), 0)
            start.assert_not_called()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "voicevox" / "vvpp-engines"
            for name in ("one", "two"):
                folder = root / name
                folder.mkdir(parents=True)
                (folder / "engine_manifest.json").write_text("{}")
                (folder / "run.exe").touch()
            with patch.dict(os.environ, {"APPDATA": directory}, clear=True), \
                 patch.object(engine.sys, "platform", "win32"), \
                 patch.object(engine, "engine_ready", return_value=False), \
                 patch.object(engine.subprocess, "Popen") as start, \
                 contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(engine.main([]), 1)
                start.assert_not_called()

    def test_engine_starts_unique_install_and_waits_for_readiness(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / "voicevox" / "vvpp-engines" / "one"
            folder.mkdir(parents=True)
            (folder / "engine_manifest.json").write_text("{}")
            executable = folder / "run.exe"
            executable.touch()
            with patch.dict(os.environ, {"APPDATA": directory}, clear=True), \
                 patch.object(engine.sys, "platform", "win32"), \
                 patch.object(engine, "engine_ready", side_effect=[False, True]), \
                 patch.object(engine.subprocess, "Popen") as start, \
                 contextlib.redirect_stdout(io.StringIO()):
                start.return_value.wait.return_value = 0
                self.assertEqual(engine.main([]), 0)
                start.assert_called_once_with([str(executable), "--port", "50021"], cwd=folder)
                start.return_value.wait.assert_called_once_with()

    def test_engine_stops_what_it_started_on_interrupt(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / "voicevox" / "vvpp-engines" / "one"
            folder.mkdir(parents=True)
            (folder / "engine_manifest.json").write_text("{}")
            (folder / "run.exe").touch()
            with patch.dict(os.environ, {"APPDATA": directory}, clear=True), \
                 patch.object(engine.sys, "platform", "win32"), \
                 patch.object(engine, "engine_ready", side_effect=[False, True]), \
                 patch.object(engine.subprocess, "Popen") as start, \
                 contextlib.redirect_stdout(io.StringIO()):
                start.return_value.wait.side_effect = [KeyboardInterrupt, 0]
                self.assertEqual(engine.main([]), 0)
                start.return_value.terminate.assert_called_once_with()

    def test_engine_check_reports_availability_without_starting(self):
        with patch.object(engine.subprocess, "Popen") as start:
            for ready, skip, code in ((True, "", 0), (False, "", 1), (False, "1", 0)):
                with self.subTest(ready=ready, skip=skip), \
                     patch.dict(os.environ, {"UKAGAKA_SKIP_ENGINE": skip}, clear=True), \
                     patch.object(engine, "engine_ready", return_value=ready), \
                     contextlib.redirect_stdout(io.StringIO()), \
                     contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(engine.main(["--check"]), code)
            start.assert_not_called()

    def test_helpers_read_engine_from_config(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".ukagaka").write_text(
                '[voice]\nengine = "http://example.test:50099"\n', encoding="utf-8")
            with patch.object(sample, "ROOT", root):
                self.assertEqual(sample.configured_engine(None),
                                 "http://example.test:50099")
                self.assertEqual(sample.configured_engine("http://other.test:1/"),
                                 "http://other.test:1")
            with patch.object(engine, "ROOT", root):
                self.assertEqual(engine.configured_engine(None),
                                 "http://example.test:50099")

    def test_open_pages_uses_config_ports(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "c.ukagaka"
            config.write_text(
                '[hub]\nlisten_host = "0.0.0.0"\nlisten_port = 9999\n'
                '[irc]\nlisten_host = "localhost"\nlisten_port = 9998\n',
                encoding="utf-8")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(
                    open_pages.main(["--kind", "admin", "--config", str(config)]), 0)
            lines = output.getvalue().splitlines()
            self.assertEqual(lines[0], "http://127.0.0.1:9999/")
            self.assertEqual(lines[1], "http://localhost:9998/")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(
                    open_pages.main(["--kind", "chat", "--config", str(config)]), 0)
            self.assertEqual(output.getvalue().strip(), "http://localhost:9998/chat.html")

    def test_check_reports_reachable_and_unreachable(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path.endswith("/version"):
                    body = b'"v-test"'
                else:
                    body = b'{"service":"hub","status":"running"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            fake_port = server.server_address[1]
            with tempfile.TemporaryDirectory() as directory:
                config = Path(directory) / "c.ukagaka"
                config.write_text(
                    f'[hub]\nlisten_host = "127.0.0.1"\nlisten_port = {fake_port}\n'
                    '[voice]\nengine = "http://127.0.0.1:1"\n',
                    encoding="utf-8")
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    code = check.main(["--config", str(config), "--timeout", "1"])
                self.assertEqual(code, 1)
                text = output.getvalue()
                self.assertIn("HUB", text)
                self.assertIn("running", text)
                self.assertIn("ENGINE", text)
        finally:
            server.shutdown()
            server.server_close()

    def test_stop_one_uses_instance_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(stop_services.stop_one("hub", root), "not-running")
            listener = socket.socket()
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            port = listener.getsockname()[1]
            service_dir = root / "services" / "hub"
            service_dir.mkdir(parents=True)
            token = "x" * 64
            (service_dir / ".instance.json").write_text(
                json.dumps({"port": port, "token": token}), encoding="utf-8")

            def accept():
                conn, _ = listener.accept()
                with conn:
                    self.assertEqual(conn.recv(128).decode().strip(), token)
                    conn.sendall(b"stopping\n")

            thread = threading.Thread(target=accept, daemon=True)
            thread.start()
            try:
                self.assertEqual(stop_services.stop_one("hub", root), "stopping")
            finally:
                thread.join(timeout=5)
                listener.close()

    def test_delete_voice_lists_residual_files_without_deleting(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "services" / "voice"
            for name in ("txt", "wav", "mp3", "done"):
                (base / name).mkdir(parents=True)
            (base / "txt" / "memo.txt").write_text("memo", encoding="utf-8")
            (base / "txt" / "abc_3.txt").write_text("wait", encoding="utf-8")
            (base / "wav" / "abc_3_000001.wav").write_bytes(b"wav")
            residual = {path.name: reason for path, reason
                        in delete_voice.residual_files(base / "done", base / "mp3")}
            self.assertIn("規格外", residual["memo.txt"])
            self.assertIn("合成待ち", residual["abc_3.txt"])
            self.assertIn("再生待ち", residual["abc_3_000001.wav"])
            self.assertTrue((base / "txt" / "memo.txt").exists())

    def test_link_run_places_link_in_repo_even_from_other_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            repo = base / "repo"
            (repo / "helper").mkdir(parents=True)
            script = repo / "helper" / "link-run.sh"
            shutil.copy2(ROOT / "helper" / "link-run.sh", script)
            folder = base / "home" / ".config" / "voicevox" / "vvpp-engines" / "engine"
            folder.mkdir(parents=True)
            (folder / "engine_manifest.json").write_text("{}")
            (folder / "run").touch()
            (folder / "run").chmod(0o755)
            result = subprocess.run(
                ["bash", str(script)], cwd=base,
                env={**os.environ, "HOME": str(base / "home")},
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((repo / "voicevox-run").resolve(), folder / "run")
            self.assertFalse((base / "voicevox-run").exists())


if __name__ == "__main__":
    unittest.main()
