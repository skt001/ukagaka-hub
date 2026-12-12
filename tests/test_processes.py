import asyncio
import json
import os
import shutil
import signal
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

# Tests talk to loopback services directly; environment proxies must not intercept.
urlopen = build_opener(ProxyHandler({})).open


ROOT = Path(__file__).resolve().parents[1]


def available_ports(count):
    sockets = [socket.socket() for _ in range(count)]
    try:
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()


class ProcessTests(unittest.IsolatedAsyncioTestCase):
    def deployment(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        for name in ("hub.py", "irc.py", "sstp.py", "voice.py"):
            shutil.copy2(ROOT / name, root / name)
        shutil.copytree(ROOT / "common", root / "common",
                        ignore=shutil.ignore_patterns("__pycache__"))
        return root

    async def test_each_service_rejects_duplicate_and_replaces_own_instance(self):
        root = self.deployment()
        http_port, client_port, upstream_port = available_ports(3)

        async def wait_ready(process):
            for _ in range(120):
                if process.returncode is not None:
                    self.fail(f"service exited: {(await process.stderr.read()).decode()}")
                try:
                    reader, writer = await asyncio.open_connection("127.0.0.1", http_port)
                    writer.close()
                    await writer.wait_closed()
                    return
                except OSError:
                    await asyncio.sleep(0.05)
            self.fail("service did not start")

        for service in ("hub", "irc", "sstp", "voice"):
            with self.subTest(service=service):
                args = ["--listen-host", "127.0.0.1", "--listen-port", str(http_port)]
                if service == "irc":
                    args += ["--client-port", str(client_port), "--server", "127.0.0.1",
                             "--port", str(upstream_port), "--no-tls", "--no-use-hub"]
                elif service == "sstp":
                    args += ["--client-port", str(client_port), "--no-use-target"]

                async def start(extra=()):
                    return await asyncio.create_subprocess_exec(
                        sys.executable, str(root / f"{service}.py"), *args, *extra,
                        cwd=root, stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.PIPE,
                    )

                first = await start()
                replacement = None
                try:
                    await wait_ready(first)
                    duplicate = await start()
                    _, errors = await asyncio.wait_for(duplicate.communicate(), 10)
                    self.assertNotEqual(duplicate.returncode, 0)
                    self.assertIn(b"already running", errors)
                    self.assertIsNone(first.returncode)
                    replacement = await start(["--replace"])
                    await asyncio.wait_for(first.wait(), 20)
                    self.assertEqual(first.returncode, 0,
                                     (await first.stderr.read()).decode())
                    await wait_ready(replacement)
                finally:
                    for process in (first, replacement):
                        if process is not None and process.returncode is None:
                            process.terminate()
                            await asyncio.wait_for(process.wait(), 10)

    async def test_replace_does_not_stop_unrelated_listener(self):
        root = self.deployment()
        port = available_ports(1)[0]
        server = await asyncio.start_server(lambda reader, writer: writer.close(), "127.0.0.1", port)
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable, str(root / "hub.py"), "--listen-port", str(port),
                "--replace", cwd=root, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, errors = await asyncio.wait_for(process.communicate(), 10)
            self.assertNotEqual(process.returncode, 0)
            self.assertIn(b"Address already in use", errors)
            self.assertTrue(server.is_serving())
        finally:
            server.close()
            await server.wait_closed()

    async def test_replace_reports_timeout_without_forcing_locked_process(self):
        root = self.deployment()
        holder = await asyncio.create_subprocess_exec(
            sys.executable, "-u", "-c",
            "from common.instance import service_instance\n"
            "import time\n"
            "with service_instance('hub', False) as instance:\n"
            "    instance.on_replace(lambda: None)\n"
            "    print('ready', flush=True)\n"
            "    time.sleep(30)\n",
            cwd=root, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            self.assertEqual(await asyncio.wait_for(holder.stdout.readline(), 5), b"ready\n")
            replacement = await asyncio.create_subprocess_exec(
                sys.executable, "-c",
                "import common.instance as i\n"
                "i.WAIT_SECONDS = 0.5\n"
                "with i.service_instance('hub', True): pass\n",
                cwd=root, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            _, errors = await asyncio.wait_for(replacement.communicate(), 5)
            self.assertNotEqual(replacement.returncode, 0)
            self.assertIn(b"could not stop existing hub", errors)
            self.assertIsNone(holder.returncode)
        finally:
            if holder.returncode is None:
                holder.terminate()
                await asyncio.wait_for(holder.wait(), 5)

    @unittest.skipIf(os.name == "nt", "requires bash")
    async def test_linux_launcher_replaces_running_launcher(self):
        root = self.deployment()
        (root / "helper").mkdir()
        shutil.copy2(ROOT / "helper" / "start-services.sh", root / "helper")
        hub, irc, sstp, voice, client, input_port, upstream = available_ports(7)
        (root / ".ukagaka").write_text(
            f"[hub]\nlisten_port = {hub}\nuse_sstp = false\n"
            f"[irc]\nlisten_port = {irc}\nclient_port = {client}\n"
            f"server = '127.0.0.1'\nport = {upstream}\ntls = false\nuse_hub = false\n"
            f"[sstp]\nlisten_port = {sstp}\nclient_port = {input_port}\nuse_target = false\n"
            f"[voice]\nlisten_port = {voice}\n", encoding="utf-8"
        )

        async def start():
            return await asyncio.create_subprocess_exec(
                "bash", str(root / "helper" / "start-services.sh"), cwd=root,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )

        async def wait_started(process):
            for _ in range(200):
                if process.returncode is not None:
                    self.fail(f"launcher exited: {(await process.stderr.read()).decode()}")
                try:
                    for port in (hub, irc, sstp, voice):
                        reader, writer = await asyncio.open_connection("127.0.0.1", port)
                        writer.close()
                        await writer.wait_closed()
                    return
                except OSError:
                    await asyncio.sleep(0.05)
            self.fail("launcher services did not start")

        first = await start()
        second = None
        try:
            await wait_started(first)
            second = await start()
            await asyncio.wait_for(first.wait(), 20)
            await wait_started(second)
            self.assertIsNone(second.returncode)
        finally:
            for process in (first, second):
                if process is not None and process.returncode is None:
                    process.send_signal(signal.SIGINT)
                    await asyncio.wait_for(process.wait(), 15)

    async def test_each_service_logs_reachable_web_ui_on_startup(self):
        root = self.deployment()
        for service in ("hub", "irc", "sstp", "voice"):
            shutil.copytree(ROOT / "services" / service / "web",
                            root / "services" / service / "web")
        http_port, client_port, upstream_port = available_ports(3)
        for service in ("hub", "irc", "sstp", "voice"):
            with self.subTest(service=service):
                args = ["--listen-host", "0.0.0.0", "--listen-port", str(http_port)]
                if service == "irc":
                    args += ["--client-port", str(client_port), "--server", "127.0.0.1",
                             "--port", str(upstream_port), "--no-tls", "--no-use-hub"]
                elif service == "sstp":
                    args += ["--client-port", str(client_port)]
                process = await asyncio.create_subprocess_exec(
                    sys.executable, str(root / f"{service}.py"), *args, cwd=root,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
                )
                try:
                    log = root / "services" / service / "log" / "system.log"
                    expected = f"Web UI: http://localhost:{http_port}/"
                    for _ in range(100):
                        if process.returncode is not None:
                            self.fail(f"{service} exited: {(await process.stderr.read()).decode()}")
                        if log.exists() and expected in log.read_text(encoding="utf-8"):
                            break
                        await asyncio.sleep(0.05)
                    else:
                        self.fail(f"{service} did not log {expected}")

                    def get_page():
                        with urlopen(f"http://127.0.0.1:{http_port}/", timeout=3) as response:
                            return response.status

                    self.assertEqual(await asyncio.to_thread(get_page), 200)
                finally:
                    if process.returncode is None:
                        process.terminate()
                    await asyncio.wait_for(process.wait(), 5)

    async def test_sstp_with_no_targets_keeps_plain_file_until_enabled(self):
        root = self.deployment()
        http_port, client_port = available_ports(2)
        (root / ".ukagaka").write_text(
            f"[sstp]\nuse_target = false\nuse_hub = false\n"
            f"listen_port = {http_port}\nclient_port = {client_port}\n",
            encoding="utf-8",
        )
        api = root / "services" / "sstp" / "api"
        api.mkdir(parents=True)
        plain = api / "text.txt"
        plain.write_text("pending text", encoding="utf-8")
        process = await asyncio.create_subprocess_exec(
            sys.executable, str(root / "sstp.py"), cwd=root,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        try:
            for _ in range(100):
                if process.returncode is not None:
                    self.fail(f"SSTP exited: {(await process.stderr.read()).decode()}")
                try:
                    reader, writer = await asyncio.open_connection("127.0.0.1", http_port)
                    writer.close()
                    await writer.wait_closed()
                    break
                except OSError:
                    await asyncio.sleep(0.05)
            else:
                self.fail("SSTP did not start")
            await asyncio.sleep(0.6)
            self.assertEqual(plain.read_text(encoding="utf-8"), "pending text")
            self.assertFalse((api / "send.txt").exists())
        finally:
            if process.returncode is None:
                process.terminate()
            await asyncio.wait_for(process.wait(), 5)

        received = asyncio.get_running_loop().create_future()

        async def target(reader, writer):
            try:
                data = await reader.readuntil(b"\r\n\r\n")
                if not received.done():
                    received.set_result(data)
                writer.write(b"SSTP/1.1 200 OK\r\n\r\n")
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        target_server = await asyncio.start_server(target, "127.0.0.1", 0)
        target_port = target_server.sockets[0].getsockname()[1]
        process = await asyncio.create_subprocess_exec(
            sys.executable, str(root / "sstp.py"), "--use-target",
            "--target-port", str(target_port), cwd=root,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        try:
            data = await asyncio.wait_for(received, 5)
            self.assertIn(b"Script: \\0pending text\\e\r\n", data)
        finally:
            if process.returncode is None:
                process.terminate()
            await asyncio.wait_for(process.wait(), 5)
            target_server.close()
            await target_server.wait_closed()

    async def test_no_forward_private_option_suppresses_incoming_dm(self):
        root = self.deployment()
        port = available_ports(1)[0]
        process = await asyncio.create_subprocess_exec(
            sys.executable, str(root / "hub.py"),
            "--listen-port", str(port), "--no-forward-private",
            cwd=root,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            for _ in range(100):
                if process.returncode is not None:
                    self.fail(f"HUB exited: {(await process.stderr.read()).decode()}")
                try:
                    reader, writer = await asyncio.open_connection("127.0.0.1", port)
                    writer.close()
                    await writer.wait_closed()
                    break
                except OSError:
                    await asyncio.sleep(0.05)
            else:
                self.fail("HUB did not start")

            def post_private():
                body = json.dumps({
                    "nickname": "alice", "target": "bot",
                    "text": "private", "private": True,
                }).encode()
                request = Request(f"http://127.0.0.1:{port}/v1/events/irc", data=body)
                with urlopen(request, timeout=3) as response:
                    return json.loads(response.read())

            self.assertEqual(await asyncio.to_thread(post_private), {"status": "queued"})
            for _ in range(100):
                if "Incoming private message ignored" in (root / "services/hub/log/system.log").read_text():
                    break
                await asyncio.sleep(0.05)
            else:
                self.fail("HUB did not ignore private message")
        finally:
            if process.returncode is None:
                process.terminate()
            await asyncio.wait_for(process.wait(), 5)

    async def test_real_processes_route_irc_and_accept_inside_client(self):
        ghost_data = asyncio.Future()
        private_data = asyncio.Future()
        own_data = asyncio.Future()
        upstream_joined = asyncio.Event()
        upstream_privmsg = asyncio.Future()
        upstream_plain = asyncio.Future()
        upstream_done = asyncio.Event()

        async def ghost(reader, writer):
            try:
                data = await reader.readuntil(b"\r\n\r\n")
                if not ghost_data.done():
                    ghost_data.set_result(data)
                elif not private_data.done():
                    private_data.set_result(data)
                elif not own_data.done():
                    own_data.set_result(data)
                writer.write(b"SSTP/1.1 200 OK\r\n\r\n")
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async def upstream(reader, writer):
            try:
                await reader.readline()
                await reader.readline()
                writer.write(b":server 001 bot :welcome\r\n")
                await writer.drain()
                await reader.readline()
                writer.write(
                    b":bot!u@host JOIN :#test\r\n"
                    b":server 353 bot = #test :bot alice\r\n"
                    b":server 366 bot #test :end\r\n"
                    b":alice!u@host PRIVMSG #test :hello\r\n"
                    b":alice!u@host PRIVMSG bot :private \\e%\r\n"
                )
                await writer.drain()
                upstream_joined.set()
                while line := await reader.readline():
                    if line.startswith(b"PRIVMSG ") and not upstream_privmsg.done():
                        upstream_privmsg.set_result(line)
                    elif line == b"PRIVMSG #test :plain text\r\n" and not upstream_plain.done():
                        upstream_plain.set_result(line)
            finally:
                writer.close()
                await writer.wait_closed()
                upstream_done.set()

        ghost_server = await asyncio.start_server(ghost, "127.0.0.1", 0)
        irc_server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        ghost_port = ghost_server.sockets[0].getsockname()[1]
        irc_port = irc_server.sockets[0].getsockname()[1]
        hub_port, sstp_port, client_port, irc_http_port, sstp_client_port = available_ports(5)
        root = self.deployment()
        (root / ".ukagaka").write_text(
            f"""\
[irc]
server = "127.0.0.1"
port = {irc_port}
tls = false
nick = "bot"
username = "test"
channel = ["#test"]
client_port = {client_port}
listen_port = {irc_http_port}
hub_url = "http://127.0.0.1:{hub_port}"
[hub]
listen_port = {hub_port}
sstp_url = "http://127.0.0.1:{sstp_port}"
[sstp]
listen_port = {sstp_port}
target_port = {ghost_port}
client_port = {sstp_client_port}
""",
            encoding="utf-8",
        )
        processes = []
        irc_process = None

        async def launch(script, *args):
            process = await asyncio.create_subprocess_exec(
                sys.executable, str(root / script), *args,
                cwd=root,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            processes.append(process)
            return process

        async def ready(port, process):
            for _ in range(100):
                if process.returncode is not None:
                    self.fail(f"process exited: {(await process.stderr.read()).decode()}")
                try:
                    reader, writer = await asyncio.open_connection("127.0.0.1", port)
                    writer.close()
                    await writer.wait_closed()
                    return
                except OSError:
                    await asyncio.sleep(0.05)
            self.fail(f"port {port} did not start")

        try:
            sstp_process = await launch("sstp.py")
            await ready(sstp_port, sstp_process)
            hub_process = await launch("hub.py")
            await ready(hub_port, hub_process)
            irc_process = await launch("irc.py")
            await ready(client_port, irc_process)
            await ready(irc_http_port, irc_process)
            await asyncio.wait_for(upstream_joined.wait(), 5)
            request = await asyncio.wait_for(ghost_data, 5)
            self.assertIn(b"Script: \\1[#test] alice: hello\\e\r\n", request)
            private_request = await asyncio.wait_for(private_data, 5)
            self.assertIn(
                b"Script: \\1[DM] alice: private \\\\e\\%\\e\r\n",
                private_request,
            )

            reader, writer = await asyncio.open_connection("127.0.0.1", client_port)
            try:
                writer.write(b"NICK guest\r\nUSER guest 0 * :guest\r\n")
                await writer.drain()
                while True:
                    line = await asyncio.wait_for(reader.readline(), 3)
                    self.assertTrue(line, "client disconnected before channel snapshot")
                    if b" 366 " in line:
                        break
                writer.write(b"PRIVMSG #test :from client\r\n")
                await writer.drain()
                self.assertEqual(
                    await asyncio.wait_for(upstream_privmsg, 3),
                    b"PRIVMSG #test :from client\r\n",
                )
                self.assertIn(
                    b"Script: \\0from client\\e\r\n",
                    await asyncio.wait_for(own_data, 5),
                )

                def put_plain():
                    request = Request(f"http://127.0.0.1:{irc_http_port}/files/api/text.txt",
                                      data=b"plain text", method="PUT")
                    with urlopen(request, timeout=3) as response:
                        self.assertEqual(response.status, 200)

                await asyncio.to_thread(put_plain)
                self.assertEqual(await asyncio.wait_for(upstream_plain, 5),
                                 b"PRIVMSG #test :plain text\r\n")
            finally:
                writer.close()
                await writer.wait_closed()
        finally:
            for process in reversed(processes):
                if process.returncode is None:
                    process.terminate()
                # IRC shutdown waits up to 3s for the upstream QUIT reply
                # (irc.py quit_upstream), so 5s flakes under load.
                await asyncio.wait_for(process.wait(), 20)
            if irc_process is not None and upstream_joined.is_set():
                await asyncio.wait_for(upstream_done.wait(), 3)
            irc_server.close()
            ghost_server.close()
            await irc_server.wait_closed()
            await ghost_server.wait_closed()


if __name__ == "__main__":
    unittest.main()
