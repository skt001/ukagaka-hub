"""Cooperative, repository-local service instance replacement."""

import contextlib
import errno
import hmac
import json
import os
import secrets
import socket
import tempfile
import threading
import time
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

ROOT = Path(__file__).resolve().parent.parent
WAIT_SECONDS = 30
stopping = threading.Event()


def try_lock(file):
    try:
        if os.name == "nt":
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise
    return True


def send_stop(port, token):
    with socket.create_connection(("127.0.0.1", port), timeout=1) as peer:
        peer.settimeout(1)
        peer.sendall((token + "\n").encode("ascii"))
        with peer.makefile("rb") as response:
            reply = response.readline(16)
    if reply != b"stopping\n":
        raise OSError("instance did not acknowledge stop request")


def request_stop(directory):
    """Ask the instance recorded in directory/.instance.json to stop."""
    data = json.loads((Path(directory) / ".instance.json").read_text(encoding="utf-8"))
    port, token = data["port"], data["token"]
    if type(port) is not int or not 1 <= port <= 65535 \
            or not isinstance(token, str) or len(token) != 64:
        raise ValueError("invalid instance metadata")
    send_stop(port, token)


class ServiceInstance:
    def __init__(self, service, replace):
        self.service = service
        self.replace = replace
        self.directory = ROOT / "services" / service
        self.lock = None
        self.listener = None
        self.thread = None
        self.callback = None
        self.callback_ready = threading.Event()
        self.closed = threading.Event()

    def __enter__(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        self.lock = (self.directory / ".instance.lock").open("a+b")
        try:
            self.acquire()
            self.start_control()
        except BaseException:
            if self.listener is not None:
                self.listener.close()
            self.lock.close()
            raise
        return self

    def acquire(self):
        deadline = time.monotonic() + WAIT_SECONDS
        metadata = self.directory / ".instance.json"
        requested = None
        last_error = None
        while not try_lock(self.lock):
            if not self.replace:
                raise RuntimeError(f"{self.service} is already running; use --replace to stop it")
            if time.monotonic() >= deadline:
                detail = f": {last_error}" if last_error else ""
                raise RuntimeError(
                    f"could not stop existing {self.service} within {WAIT_SECONDS} seconds{detail}"
                )
            try:
                data = json.loads(metadata.read_text(encoding="utf-8"))
                port, token = data["port"], data["token"]
                if type(port) is not int or not 1 <= port <= 65535 or \
                        not isinstance(token, str) or len(token) != 64:
                    raise ValueError("invalid instance metadata")
                if token != requested:
                    send_stop(port, token)
                    requested = token
                    last_error = None
                    print(f"Stopping existing {self.service}.", flush=True)
            except (OSError, ValueError, KeyError, TypeError, UnicodeError) as error:
                # Metadata may be changing while another instance starts or exits.
                last_error = error
            time.sleep(0.1)

    def start_control(self):
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(4)
        self.listener.settimeout(0.2)
        self.token = secrets.token_hex(32)
        metadata = {"port": self.listener.getsockname()[1], "token": self.token}
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                             dir=self.directory, prefix=".instance-",
                                             delete=False) as output:
                temporary = Path(output.name)
                json.dump(metadata, output)
            os.replace(temporary, self.directory / ".instance.json")
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while not self.closed.is_set():
            try:
                peer, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                if not self.closed.is_set():
                    raise
                return
            with peer:
                peer.settimeout(1)
                try:
                    data = bytearray()
                    while b"\n" not in data and len(data) < 65:
                        chunk = peer.recv(65 - len(data))
                        if not chunk:
                            break
                        data.extend(chunk)
                    token = data.decode("ascii").removesuffix("\n")
                    if not hmac.compare_digest(token, self.token):
                        continue
                    already_stopping = stopping.is_set()
                    stopping.set()
                except (OSError, UnicodeError):
                    continue
                try:
                    peer.sendall(b"stopping\n")
                except OSError:
                    pass
                if already_stopping:
                    return
                while not self.callback_ready.wait(0.1):
                    if self.closed.is_set():
                        return
                self.callback()
                return

    def on_replace(self, callback):
        self.callback = callback
        self.callback_ready.set()

    def __exit__(self, exc_type, exc_value, traceback):
        self.closed.set()
        if self.thread is not None:
            self.thread.join(timeout=2)
        if self.listener is not None:
            self.listener.close()
        self.lock.close()


@contextlib.contextmanager
def service_instance(service, replace):
    try:
        instance = ServiceInstance(service, replace)
        instance.__enter__()
    except (OSError, RuntimeError) as error:
        raise SystemExit(f"{service}: {error}") from error
    try:
        yield instance
    finally:
        instance.__exit__(None, None, None)
