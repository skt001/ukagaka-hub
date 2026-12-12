"""Shared HTTP file and static-page handling for the independent services."""

import ipaddress
import json
import logging
import logging.handlers
import mimetypes
import os
import re
import shutil
import signal
import tempfile
import threading
import time
import tomllib
from datetime import datetime, timezone
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlsplit


ROOT = Path(__file__).resolve().parent.parent
SHARED_ROOT = Path(__file__).resolve().parent


CHANNELS = ("server", "client", "system")
LEVELS = {
    "none": logging.CRITICAL + 1, "error": logging.ERROR, "warn": logging.WARNING,
    "info": logging.INFO, "debug": logging.DEBUG, "all": logging.DEBUG,
}
# Console thresholds per log channel; the files always record everything.
DEFAULT_CONSOLE = {"server": "warn", "client": "warn", "system": "info"}
CONFIG_SECTIONS = {"irc", "hub", "sstp", "voice", "log"}
LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"
LOG_MAX_BYTES = 1024 * 1024
LOG_BACKUP_COUNT = 3
LOG_HEADER = re.compile(rb"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} (DEBUG|INFO|WARNING|ERROR|CRITICAL) ")
# Idle timeout for one accepted HTTP connection (per socket operation, not
# a total request deadline). The IRC local client endpoint is not HTTP and
# stays exempt: an idle local client connection is a normal state there.
REQUEST_TIMEOUT = 30
# Custom header the bundled pages send on writes; a cross-site simple
# request cannot set it without a preflight the services never approve.
WRITE_HEADER = "X-Ukagaka-Request"
# Pages and assets shared by every service (served from the script directory).
SHARED = {
    "/_ui.js": "web_ui.js", "/_ui.css": "web_ui.css",
    "/_log.js": "web_log.js", "/log.html": "web_log.html",
}


def prepare(service):
    root = ROOT / "services" / service
    for name in ("api", "log"):
        (root / name).mkdir(parents=True, exist_ok=True)
    (root / "api" / "text.d").mkdir(parents=True, exist_ok=True)
    return root


def add_log_argument(parser):
    parser.add_argument(
        "--log", action="append", metavar="CHANNEL=LEVEL",
        help="console level per log: server|client|system = none|error|warn|info|debug|all "
             "(repeatable; defaults: server=warn client=warn system=info; files record everything)",
    )


def resolve_log(parser, args, config):
    """Merge console levels: built-in defaults, then the [log] table, then --log."""
    levels = dict(DEFAULT_CONSOLE)
    table = config.get("log", {})
    if not isinstance(table, dict):
        parser.error("[log] must be a table")
    items = list(table.items())
    for text in args.log or []:
        name, separator, value = text.partition("=")
        if not separator:
            parser.error(f"--log expects CHANNEL=LEVEL, got: {text}")
        items.append((name.strip(), value.strip()))
    for name, value in items:
        if name not in CHANNELS:
            parser.error(f"unknown log channel: {name} (use {', '.join(CHANNELS)})")
        if value not in LEVELS:
            parser.error(f"invalid log level for {name}: {value} (use {', '.join(LEVELS)})")
        levels[name] = value
    return levels


def load_config(parser, path, explicit=False):
    try:
        with path.open("rb") as file:
            config = tomllib.load(file)
    except FileNotFoundError:
        if explicit:
            parser.error(f"configuration file not found: {path}")
        return {}
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        parser.error(f"cannot read configuration {path}: {error}")
    unknown = set(config) - CONFIG_SECTIONS
    if unknown:
        parser.error(f"unknown configuration section: {sorted(unknown)[0]}")
    return config


def config_candidates(explicit=None):
    """Configuration locations in priority order: --config, ./.ukagaka, ~/.ukagaka."""
    if explicit is not None:
        return [Path(explicit)]
    candidates = [Path(".ukagaka")]
    try:
        home = Path.home()
    except RuntimeError:
        home = None
    if home is not None:
        candidates.append(home / ".ukagaka")
    return candidates


def resolve_config(explicit=None):
    """Return (chosen path or None, every candidate checked).

    Only existence falls through to the next candidate: a chosen file that
    cannot be read or parsed is an error in load_config, never a reason to
    silently use the home configuration instead.
    """
    candidates = config_candidates(explicit)
    for candidate in candidates:
        if candidate.is_file():
            return candidate, candidates
    return None, candidates


def load_resolved_config(parser, explicit=None):
    """Load the first existing candidate; return (config, chosen, checked)."""
    if explicit is not None:
        path = Path(explicit)
        return load_config(parser, path, True), path, [path]
    chosen, checked = resolve_config()
    if chosen is None:
        return {}, None, checked
    return load_config(parser, chosen), chosen, checked


def attach_config_info(args, chosen, checked, config):
    """Remember the resolution on args for the startup log line."""
    args.config_path = str(chosen) if chosen is not None else None
    args.config_checked = [str(place) for place in checked]
    args.config_sections = config_summary(config)
    return config


def config_summary(config):
    return {name: len(table) for name, table in sorted(config.items())
            if isinstance(table, dict)}


def log_config_info(logger, args):
    """Log which configuration file was read and where else was checked."""
    chosen = getattr(args, "config_path", None)
    checked = getattr(args, "config_checked", None) or []
    sections = getattr(args, "config_sections", None) or {}
    places = ", ".join(str(Path(place).resolve()) for place in checked) or "(none)"
    if chosen:
        detail = ", ".join(f"{name}={count}" for name, count in sections.items())
        logger.info("Read configuration file %s (sections/items: %s; checked: %s)",
                    Path(chosen).resolve(), detail or "none", places)
    else:
        logger.info("No configuration file found (checked: %s); "
                    "starting with built-in defaults", places)


def install_sigterm_handler():
    """Make SIGTERM take the same shutdown path as Ctrl+C (KeyboardInterrupt)."""
    def handler(signum, frame):
        raise KeyboardInterrupt
    try:
        signal.signal(signal.SIGTERM, handler)
    except (OSError, ValueError):
        pass


def apply_section(parser, args, config, name, defaults, numeric=(), types=None):
    """Validate the [name] table against defaults, then fill args: CLI, config, default.

    A config value must have the same type as its default; keys in numeric
    also accept the other numeric type (an int default accepts a float and
    the reverse). types overrides the expected type for keys whose default
    carries no type, such as None.
    """
    section = config.get(name, {})
    if not isinstance(section, dict):
        parser.error(f"[{name}] must be a table")
    for key, value in section.items():
        if key not in defaults:
            parser.error(f"unknown [{name}] setting: {key}")
        expected = (types or {}).get(key, type(defaults[key]))
        if not (type(value) is expected or key in numeric and type(value) in (int, float)):
            parser.error(f"invalid type for [{name}].{key}")
    for key, default in defaults.items():
        if getattr(args, key) is None:
            setattr(args, key, section.get(key, default))
    return section


def validate_http_url(value, allow_empty=False):
    if allow_empty and value == "":
        return
    try:
        url = urlsplit(value)
        if url.scheme not in ("http", "https") or not url.hostname:
            raise ValueError("invalid URL")
        # Callers append paths such as "/v1/send" to this URL, so a path
        # prefix, query, fragment and userinfo components can never work
        # and fail late.
        if url.username is not None or url.password is not None or url.query or url.fragment \
                or url.path not in ("", "/") \
                or "?" in value or "#" in value \
                or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("invalid URL")
        if url.port is not None and not 1 <= url.port <= 65535:
            raise ValueError("invalid port")
    except ValueError as error:
        raise ValueError("must be a valid HTTP(S) URL") from error


class LogFileHandler(logging.handlers.RotatingFileHandler):
    """A rotating FileHandler that terminates records with LF on every platform."""

    def _open(self):
        return open(self.baseFilename, self.mode, encoding=self.encoding,
                    errors=self.errors, newline="\n")


def setup_logging(service, levels):
    """Give each channel its own file under log/ and a console handler at its own level."""
    root = prepare(service)
    formatter = logging.Formatter(LOG_FORMAT)
    for channel in CHANNELS:
        logger = logging.getLogger(f"{service}.{channel}")
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
        file_handler = LogFileHandler(root / "log" / f"{channel}.log",
                                      maxBytes=LOG_MAX_BYTES,
                                      backupCount=LOG_BACKUP_COUNT, encoding="utf-8")
        file_handler.setFormatter(formatter)
        console = logging.StreamHandler()
        console.setFormatter(formatter)
        console.setLevel(LEVELS[levels[channel]])
        logger.addHandler(file_handler)
        logger.addHandler(console)


def reverse_lines(path):
    """Yield the lines of a file from last to first without reading it all."""
    with path.open("rb") as file:
        position = file.seek(0, 2)
        carry = b""
        first = True
        while position > 0:
            size = min(8192, position)
            position -= size
            file.seek(position)
            parts = (file.read(size) + carry).split(b"\n")
            carry, body = parts[0], parts[1:]
            if first and body and body[-1] == b"":
                body.pop()
            first = False
            yield from reversed(body)
        if not first:
            yield carry


def select_log(path, tail, level, q=None):
    """Return log records matching the filters, as bytes.

    Without `level` or `q`, `tail` counts lines (the historical behaviour).
    With either filter, `tail` counts matching records; a record is its
    header line plus any continuation lines, and it matches `q` when any
    of its lines contains the keyword.
    """
    if q is None and level is None:
        picked = []
        for line in reverse_lines(path):
            picked.append(line)
            if tail is not None and len(picked) >= tail:
                break
        picked.reverse()
        return b"\n".join(picked) + (b"\n" if picked else b"")
    threshold = None if level is None else LEVELS[level]
    needle = None if q is None else q.encode("utf-8")
    picked, record, count = [], [], 0

    def flush(record):
        nonlocal count
        if not record:
            return
        header = record[-1]
        match = LOG_HEADER.match(header)
        if match is not None and threshold is not None \
                and getattr(logging, match.group(1).decode()) < threshold:
            return
        if match is None and threshold is not None:
            return
        if needle is not None and not any(needle in line for line in record):
            return
        picked.extend(record)
        count += 1

    for line in reverse_lines(path):
        record.append(line)
        if LOG_HEADER.match(line):
            flush(record)
            record = []
            if tail is not None and count >= tail:
                break
    else:
        flush(record)
    picked.reverse()
    return b"\n".join(picked) + (b"\n" if picked else b"")


class PeerError(RuntimeError):
    """A failed exchange with another party; expected and never fatal, so WARNING."""

    level = logging.WARNING

    def __init__(self, action, target, phase, cause=None):
        text = f"{action} {target}: {phase}"
        super().__init__(f"{text}: {cause}" if cause is not None else text)


@contextmanager
def peer(action, target, phase):
    """Convert low-level failures inside the block into a PeerError naming the target."""
    try:
        yield
    except PeerError:
        raise
    except HTTPError as error:
        code = error.code
        error.close()
        raise PeerError(action, target, f"rejected with HTTP {code}") from error
    except (OSError, ValueError) as error:
        raise PeerError(action, target, phase, getattr(error, "reason", error)) from error


def report(logger, error, context=None):
    """The single place where failures are logged; the level comes from the error itself."""
    level = getattr(error, "level", logging.ERROR)
    channel = "client" if isinstance(error, PeerError) else "system"
    target = logging.getLogger(f"{logger.name.split('.')[0]}.{channel}")
    target.log(level, "%s: %s", context, error) if context else target.log(level, "%s", error)


def escape_controls(text):
    """Render control characters visibly, so one record stays on one line."""
    return text.encode("unicode_escape").decode("ascii")


def note_health(server, ok, error=None):
    """Remember peer-delivery outcomes for /health.

    The latest success and failure stamps stay side by side, so a success
    never hides an earlier failure. Cumulative counts are kept as well:
    a failed delivery is dropped without retry, and the failure count
    is how many deliveries have been dropped, even when the most recent
    delivery succeeded.
    """
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    lock = getattr(server, "health_lock", None)
    if lock is None:
        lock = server.health_lock = threading.Lock()
    with lock:
        if ok:
            server.health_last_ok = stamp
            server.health_success_count = getattr(server, "health_success_count", 0) + 1
        else:
            server.health_last_error = stamp
            server.health_last_error_text = str(error) if error is not None else None
            server.health_failure_count = getattr(server, "health_failure_count", 0) + 1


def health_tail(server):
    return {
        "last_success_at": getattr(server, "health_last_ok", None),
        "last_failure_at": getattr(server, "health_last_error", None),
        "last_failure": getattr(server, "health_last_error_text", None),
        "success_count": getattr(server, "health_success_count", 0),
        "failure_count": getattr(server, "health_failure_count", 0),
    }


def queue_pending_lines(server, name):
    """Count complete (newline-terminated) lines waiting in a queue file."""
    try:
        path = queue_path(server, name)
    except (OSError, AttributeError):
        return 0
    total = 0
    try:
        with path.open("rb") as file:
            while chunk := file.read(65536):
                total += chunk.count(b"\n")
    except OSError:
        return 0
    return total


class WebFiles:
    def log_request(self, code="-", size="-"):
        status = int(code) if str(code).isdigit() else 0
        level = logging.ERROR if status >= 500 else logging.WARNING if status >= 400 else logging.INFO
        logging.getLogger(f"{self.service}.server").log(
            level, "%s:%s - \"%s\" %s %s", *self.client_address[:2], escape_controls(self.requestline), code, size)

    def log_error(self, fmt, *args):
        logging.getLogger(f"{self.service}.server").warning("%s:%s - %s", *self.client_address[:2], fmt % args)

    def file_root(self):
        return getattr(self.server, "file_root", ROOT / "services" / self.service)

    def file_path(self, area, name):
        base = (self.file_root() / area).resolve()
        if not name or "\x00" in name or "\\" in name:
            raise ValueError("invalid path")
        path = (base / name).resolve()
        if not path.is_relative_to(base) or path == base:
            raise ValueError("path outside directory")
        return path

    def setup(self):
        super().setup()
        try:
            self.request.settimeout(REQUEST_TIMEOUT)
        except OSError:
            pass

    def check_write_allowed(self):
        """Reject browser writes that did not come from this service's pages.

        Requests without an Origin header are non-browser clients (curl,
        other services, tests) and are allowed. Browser requests must be
        same-origin, addressed to a loopback name or IP literal (which a
        DNS-rebinding name is not), and carry the custom header only the
        bundled pages send.
        """
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        host = self.headers.get("Host", "")
        hostname = urlsplit(f"//{host}").hostname or ""
        try:
            ipaddress.ip_address(hostname)
            host_is_ip = True
        except ValueError:
            host_is_ip = False
        allowed = (
            urlsplit(origin).netloc == host
            and (hostname == "localhost" or host_is_ip)
            and self.headers.get(WRITE_HEADER) == "1"
        )
        if not allowed:
            self.reply(403, {"error": "forbidden browser write"})
        return allowed

    def reply(self, status, body, cors=False):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        extra = (("Access-Control-Allow-Origin", "*"),) if cors else ()
        self.send_data(status, data, "application/json; charset=utf-8", extra)

    def do_PUT(self):
        self.write_file("replace")

    def do_DELETE(self):
        self.write_file("delete")

    def send_data(self, status, data, content_type, extra_headers=()):
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("X-Content-Type-Options", "nosniff")
            for name, value in extra_headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError as error:
            logging.getLogger(f"{self.service}.server").warning(
                "Failed to write response: %s", error)

    def send_file(self, status, source, content_type):
        """Stream an open binary file without loading it into memory."""
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(os.fstat(source.fileno()).st_size))
            self.end_headers()
            shutil.copyfileobj(source, self.wfile, length=65536)
        except OSError as error:
            logging.getLogger(f"{self.service}.server").warning(
                "Failed to write response: %s", error)

    def log_query(self, area):
        query = parse_qs(urlsplit(self.path).query)
        tail = query.get("tail", [None])[0]
        level = query.get("level", [None])[0]
        q = query.get("q", [None])[0] or None
        if (tail is not None or level is not None or q is not None) and area != "log":
            raise ValueError("tail, level and q apply only to log files")
        if tail is not None:
            if not (tail.isascii() and tail.isdigit() and int(tail) > 0):
                raise ValueError("tail must be a positive integer")
            tail = int(tail)
        if level is not None and level not in LEVELS:
            raise ValueError(f"level must be one of: {', '.join(LEVELS)}")
        return tail, level, q

    def get_web_or_file(self):
        path = unquote(urlsplit(self.path).path)
        if path.startswith("/files/"):
            parts = path.split("/", 3)
            if len(parts) < 3 or parts[2] not in ("api", "log"):
                self.reply(404, {"error": "not found"})
                return
            area = parts[2]
            name = parts[3] if len(parts) == 4 else ""
            if not name:
                root = self.file_root() / area
                try:
                    names = sorted(p.relative_to(root).as_posix() for p in root.rglob("*")
                                   if p.is_file() and p.resolve().is_relative_to(root.resolve())
                                   and (area != "api" or p.suffix == ".txt"))
                except OSError as error:
                    self.reply(500, {"error": "could not list files"})
                    return
                self.reply(200, {"files": names})
                return
            try:
                tail, level, q = self.log_query(area)
            except ValueError as error:
                self.reply(400, {"error": str(error)})
                return
            try:
                target = self.file_path(area, name)
                if area == "api" and (Path(name).suffix != ".txt" or target.suffix != ".txt"):
                    raise ValueError("api files must end in .txt")
            except ValueError as error:
                self.reply(403, {"error": str(error)})
                return
            if tail is not None or level is not None or q is not None:
                try:
                    data = select_log(target, tail, level, q)
                except FileNotFoundError:
                    self.reply(404, {"error": "file not found"})
                    return
                except OSError as error:
                    self.reply(500, {"error": "could not read file"})
                    return
                self.send_data(200, data, "text/plain; charset=utf-8")
                return
            try:
                source = target.open("rb")
            except FileNotFoundError:
                self.reply(404, {"error": "file not found"})
                return
            except OSError as error:
                self.reply(500, {"error": "could not read file"})
                return
            with source:
                self.send_file(200, source, "text/plain; charset=utf-8")
            return
        if path in SHARED:
            target = SHARED_ROOT / SHARED[path]
        else:
            try:
                target = self.file_path("web", "index.html" if path == "/" else path.lstrip("/"))
            except ValueError as error:
                self.reply(403, {"error": str(error)})
                return
        try:
            data = target.read_bytes()
        except FileNotFoundError:
            self.reply(404, {"error": "file not found"})
            return
        except OSError as error:
            self.reply(500, {"error": "could not read file"})
            return
        if path == "/log.html":
            data = data.replace(b"{{SERVICE}}", self.service.upper().encode())
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self.send_data(200, data, content_type)

    def write_file(self, operation):
        if not self.check_write_allowed():
            return
        path = unquote(urlsplit(self.path).path)
        if not path.startswith("/files/api/"):
            self.reply(404, {"error": "not found"})
            return
        temporary = None
        try:
            name = path[len("/files/api/"):]
            target = self.file_path("api", name)
            if Path(name).suffix != ".txt" or target.suffix != ".txt":
                raise ValueError("api files must end in .txt")
            if operation == "delete":
                with self.server.file_lock:
                    target.unlink()
            else:
                length = self.headers.get("Content-Length")
                if length is None or not length.isascii() or not length.isdigit():
                    raise ValueError("valid Content-Length required")
                size = int(length)
                # Stream the body in fixed-size chunks so memory stays
                # bounded however large Content-Length is; the target is
                # touched only once the whole body has arrived.
                with tempfile.NamedTemporaryFile(
                        mode="wb", dir=target.parent, prefix=".tmp-",
                        delete=False) as staging:
                    temporary = Path(staging.name)
                    remaining = size
                    while remaining:
                        chunk = self.rfile.read(min(65536, remaining))
                        if not chunk:
                            raise ValueError("incomplete request body")
                        staging.write(chunk)
                        remaining -= len(chunk)
                with self.server.file_lock:
                    if operation == "append":
                        with target.open("ab") as file, temporary.open("rb") as source:
                            shutil.copyfileobj(source, file, length=65536)
                    else:
                        os.replace(temporary, target)
                        temporary = None
        except ValueError as error:
            self.reply(400, {"error": str(error)})
            return
        except FileNotFoundError:
            self.reply(404, {"error": "file or parent directory not found"})
            return
        except OSError as error:
            self.reply(500, {"error": "could not write file"})
            return
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        self.reply(200, {"status": "ok"})


def configure_server(server, service):
    server.file_root = prepare(service)
    server.file_lock = threading.Lock()
    server.health_lock = threading.Lock()
    server.health_last_ok = None
    server.health_last_error = None
    server.health_last_error_text = None
    server.health_success_count = 0
    server.health_failure_count = 0


def log_web_ui(logger, server):
    host, port = server.server_address
    if host not in ("127.0.0.1", "localhost", "::1"):
        logger.warning(
            "Listening on %s: the HTTP APIs have no authentication; restrict access separately",
            host,
        )
    if host in ("0.0.0.0", "127.0.0.1"):
        host = "localhost"
    logger.info("Web UI: http://%s:%d/", host, port)


def enqueue(server, name, body):
    data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
    with server.file_lock:
        path = queue_path(server, name)
        with path.open("ab") as file:
            file.write(data)


def escape_text(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(c for c in text if c == "\n" or ord(c) >= 32 and ord(c) != 127)
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("\n", "\\n")


def log_file_read(logger, name):
    logging.getLogger(f"{logger.name.split('.')[0]}.server").info("Reading api/%s", name)


def start_text_worker(server, process, logger):
    """Process plain-text input files from the api/text.d spool, in name order.

    Each .txt file in the spool is one input: it is processed once and then
    deleted. A file whose processing fails or that changes while being
    processed is retained and skipped until its content changes. A legacy
    api/text.txt is moved into the spool as soon as it appears, so writing
    there keeps working as a drop box.
    """
    stop = threading.Event()

    def signature(stat):
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns

    def run():
        blocked = {}
        spool = queue_path(server, "text.d")
        try:
            spool.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            report(logger, error, "Could not create the text spool directory; worker stopped")
            return
        while not stop.wait(0.25):
            try:
                legacy = queue_path(server, "text.txt")
                with server.file_lock:
                    if legacy.exists():
                        target = spool / f"{time.time_ns():020d}.txt"
                        while target.exists():
                            target = spool / f"{time.time_ns():020d}.txt"
                        legacy.rename(target)
                for path in sorted(spool.glob("*.txt")):
                    if stop.is_set():
                        break
                    name = f"text.d/{path.name}"
                    try:
                        with server.file_lock:
                            try:
                                file = path.open("r", encoding="utf-8", newline=None)
                            except FileNotFoundError:
                                continue
                        with file:
                            before = os.fstat(file.fileno())
                            if blocked.get(path.name) == signature(before):
                                continue
                            log_file_read(logger, name)
                            completed = process(file, stop)
                            after = os.fstat(file.fileno())
                        if not completed:
                            logger.warning("Processing %s interrupted; file retained", name)
                            break
                        with server.file_lock:
                            current = path.stat()
                            if signature(before) != signature(after) or signature(after) != signature(current):
                                logger.error("%s changed during processing; file retained until changed", name)
                                blocked[path.name] = signature(current)
                                continue
                            path.unlink()
                            blocked.pop(path.name, None)
                    except (OSError, UnicodeError, ValueError, RuntimeError) as error:
                        report(logger, error, f"Failed to process {name}; file retained until changed")
                        try:
                            blocked[path.name] = signature(path.stat())
                        except FileNotFoundError:
                            blocked.pop(path.name, None)
                        except OSError as stat_error:
                            report(logger, stat_error, f"Could not inspect {name}; worker stopped")
                            stop.set()
            except OSError as error:
                report(logger, error, "Failed to scan the text spool; worker stopped")
                stop.set()

    thread = threading.Thread(target=run, name=f"{logger.name}-text-worker")
    thread.start()
    return stop, thread


def queue_path(server, name):
    base = (server.file_root / "api").resolve()
    path = (base / name).resolve()
    if not path.is_relative_to(base):
        raise OSError("queue path outside api directory")
    return path


def start_worker(server, queues, logger):
    stop = threading.Event()

    def run():
        while not stop.wait(0.25):
            for name, process in queues.items():
                try:
                    with server.file_lock:
                        path = queue_path(server, name)
                        if not path.exists():
                            continue
                        with path.open("r+b") as file:
                            data = file.read()
                            last = data.rfind(b"\n")
                            if last < 0:
                                continue
                            log_file_read(logger, name)
                            file.seek(0)
                            file.write(data[last + 1:])
                            file.truncate()
                    for line in data[:last].split(b"\n"):
                        try:
                            process(json.loads(line))
                        except (ValueError, UnicodeError, OSError, RuntimeError) as error:
                            report(logger, error, f"Failed to process {name}")
                except OSError as error:
                    report(logger, error, f"Failed to read queue {name}")

    thread = threading.Thread(target=run, name=f"{logger.name}-file-worker")
    thread.start()
    return stop, thread
