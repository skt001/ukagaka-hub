#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Independent IRC connection and local inside-the-bot client endpoint."""

import argparse
import asyncio
import base64
import hashlib
import json
import logging
import math
import os
import secrets
import ssl
import string
import threading
import time
from concurrent.futures import TimeoutError as FutureTimeoutError
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from common.instance import service_instance
from common.web_api import add_log_argument, apply_section, attach_config_info, configure_server, enqueue, health_tail, install_sigterm_handler, load_resolved_config, LOG_BACKUP_COUNT, LOG_MAX_BYTES, log_config_info, log_web_ui, note_health, PeerError, peer, queue_pending_lines, report, resolve_log, setup_logging, start_text_worker, start_worker, validate_http_url, WebFiles

# Configured peers are contacted directly; environment proxies
# (http_proxy and friends) must not intercept them.
urlopen = build_opener(ProxyHandler({})).open

LOG = logging.getLogger("irc.system")
CLIENT = logging.getLogger("irc.client")
SERVER = logging.getLogger("irc.server")
LINE_LIMIT = 512
MAX_BODY = 65536
PING_INTERVAL = 60
PREFIX_MARKS = (("@", "o"), ("+", "v"))
PREFIX_LETTERS = frozenset(letter for _, letter in PREFIX_MARKS)
DEFAULT_CASEMAPPING = "rfc1459"
DEFAULT_CHANTYPES = "#&"
DEFAULT_NICKLEN = 9
CLIENT_TAG_EXTRA = 8191
SERVER_TAG_EXTRA = 4096
DM_PER_PEER_LIMIT = 100
DM_TOTAL_LIMIT = 500
AWAY_PENDING_TIMEOUT = 30
AUTO_FEATURES = ("rejoin", "join-invite", "op", "op-retake")
NARUTORS_NAME = ".narutors"
REJOIN_MAX_DELAY = 300
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
_RFC1459_SPECIAL = str.maketrans("[]\\^", "{}|~")
_RFC1459_STRICT_SPECIAL = str.maketrans("[]\\", "{}|")


def parse_line(line):
    rest = line
    if rest.startswith("@"):
        _, separator, rest = rest.partition(" ")
        if not separator:
            raise ValueError("IRC tags without command")
    prefix = ""
    if rest.startswith(":"):
        prefix, separator, rest = rest[1:].partition(" ")
        if not separator:
            raise ValueError("IRC prefix without command")
    head, separator, trailing = rest.partition(" :")
    parts = head.split()
    if not parts:
        raise ValueError("IRC command missing")
    return prefix, parts[0].upper(), parts[1:] + ([trailing] if separator else [])


def irc_fold(value, casemapping=DEFAULT_CASEMAPPING):
    folded = value.translate(_ASCII_LOWER)
    if casemapping == "rfc1459":
        return folded.translate(_RFC1459_SPECIAL)
    if casemapping == "rfc1459-strict":
        return folded.translate(_RFC1459_STRICT_SPECIAL)
    return folded


def is_channel(name, chantypes=DEFAULT_CHANTYPES):
    return bool(name) and name[0] in chantypes


def strip_tags(line):
    if line.startswith("@"):
        _, separator, rest = line.partition(" ")
        return rest if separator else ""
    return line


def decode_line(raw):
    body = raw.rstrip(b"\r\n")
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        return body.decode("latin-1")


def parse_narutors(lines, source=NARUTORS_NAME):
    """Parse trusted-nick lines: one nick per line, '#' comments, blanks ignored.

    Names are kept as written; matching folds them with the casemapping in
    effect at match time. Lines containing whitespace or control characters
    are warned about and skipped so one typo cannot stop startup.
    """
    names = []
    for number, raw in enumerate(lines, 1):
        text = raw.strip()
        if not text or text.startswith("#"):
            continue
        if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in text):
            LOG.warning("Ignoring invalid line %d in %s: %r", number, source, text)
            continue
        names.append(text)
    return names


def narutors_candidates(config_path=None):
    """Trusted-nick locations in priority order, mirroring config_candidates.

    The chosen configuration file's directory comes first, then the current
    directory, then the home directory. Without a configuration file only
    the current and home directories are checked.
    """
    directories = []
    if config_path is not None:
        directories.append(Path(config_path).resolve().parent)
    directories.append(Path.cwd())
    try:
        home = Path.home()
    except RuntimeError:
        home = None
    if home is not None:
        directories.append(home)
    seen = set()
    candidates = []
    for directory in directories:
        if str(directory) in seen:
            continue
        seen.add(str(directory))
        candidates.append(directory / NARUTORS_NAME)
    return candidates


def load_narutors(config_path=None):
    """Read the first .narutors found; return [] when there is none.

    Callers invoke this only when automatic op or invite join is enabled,
    so the missing-file warning appears only in that case.
    """
    candidates = narutors_candidates(config_path)
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            raw_lines = candidate.read_bytes().splitlines()
        except OSError as error:
            LOG.warning("Could not read %s: %s; treating the trusted list as empty",
                        candidate, error)
            return []
        names = parse_narutors((decode_line(line) for line in raw_lines), str(candidate))
        LOG.info("Read %d trusted nick(s) from %s", len(names), candidate)
        return names
    LOG.warning("No %s file found (checked: %s); automatic op and invite join "
                "will not match anyone", NARUTORS_NAME,
                ", ".join(str(path) for path in candidates))
    return []


def line_too_long(raw, tag_extra):
    if len(raw) <= LINE_LIMIT:
        return False
    if tag_extra and raw.startswith(b"@"):
        space = raw.find(b" ")
        tag_len = space + 1 if space != -1 else len(raw)
        return len(raw) > LINE_LIMIT + min(tag_len, tag_extra)
    return True


class ChannelLog:
    """mIRC-style channel logs: one <channel>.log file per channel.

    A session runs from the bot joining a channel to it leaving or the
    connection ending. Utterances are "[HH:MM] <nick> text", actions and
    other events are "[HH:MM] * ...", as in common IRC log practice.
    """

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.sessions = {}

    @staticmethod
    def stamp(moment):
        return moment.strftime("%H:%M")

    @staticmethod
    def fulldate(moment):
        return moment.strftime("%a %b %d %H:%M:%S %Y")

    def _path(self, channel):
        name = "".join(
            "_" if char in '/\\<>:"|?*' or ord(char) < 32 or ord(char) == 127
            else char
            for char in channel)
        if name != channel:
            # Sanitizing can merge distinct channels ("#a/b" and "#a_b");
            # a short hash of the real name keeps their logs apart.
            # Channels needing no sanitizing keep their historical name,
            # and pre-existing logs are left where they are.
            digest = hashlib.sha1(channel.encode("utf-8")).hexdigest()[:8]
            name = f"{name}-{digest}"
        return self.root / f"{name}.log"

    def log_name(self, channel):
        return self._path(channel).name

    def append(self, channel, lines):
        path = self._path(channel)
        try:
            data = "".join(line + "\n" for line in lines).encode("utf-8")
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            # Rotate like the shared service logs (LOG_MAX_BYTES x backups).
            if size and size + len(data) > LOG_MAX_BYTES:
                for index in range(LOG_BACKUP_COUNT - 1, 0, -1):
                    backup = Path(f"{path}.{index}")
                    if backup.exists():
                        os.replace(backup, Path(f"{path}.{index + 1}"))
                os.replace(path, Path(f"{path}.1"))
            with path.open("ab") as file:
                file.write(data)
        except OSError as error:
            report(LOG, error, f"Could not write channel log {path.name}")

    def post(self, channel, body):
        self.append(channel, [f"[{self.stamp(datetime.now())}] {body}"])

    def start(self, channel):
        key = irc_fold(channel)
        if key in self.sessions:
            return
        self.sessions[key] = channel
        path = self._path(channel)
        try:
            nonempty = path.stat().st_size > 0
        except OSError:
            nonempty = False
        now = datetime.now()
        lines = [""] if nonempty else []
        lines += [
            f"Session Start: {self.fulldate(now)}",
            f"Session Ident: {channel}",
            f"[{self.stamp(now)}] * Now talking in {channel}",
        ]
        self.append(channel, lines)

    def close(self, channel):
        name = self.sessions.pop(irc_fold(channel), None)
        if name is not None:
            self.append(name, [f"Session Close: {self.fulldate(datetime.now())}"])

    def close_all(self):
        for channel in list(self.sessions.values()):
            self.close(channel)


def post_event(url, event, timeout):
    data = json.dumps(event, ensure_ascii=False).encode("utf-8")
    request = Request(url.rstrip("/") + "/v1/events/irc", data=data,
                      headers={"Content-Type": "application/json"})
    with peer("HUB", urlsplit(url).netloc, "no response or request failed"):
        with urlopen(request, timeout=timeout) as response:
            response.read(MAX_BODY)


def process_text(server, file, stop):
    if not server.bot.args.channel:
        raise ValueError("no IRC channel configured")
    channel = server.bot.args.channel[0]
    first = True
    for raw in file:
        line = raw.rstrip("\n")
        if not line.strip():
            continue
        command = f"PRIVMSG {channel} :{line}"
        if any(c in command for c in "\r\n\x00") or len((command + "\r\n").encode("utf-8")) > LINE_LIMIT:
            raise ValueError("IRC message contains a delimiter or exceeds 512 bytes")
        if not first and stop.wait(server.bot.args.interval):
            return False
        enqueue(server, "command.txt", {"line": command})
        first = False
    if first:
        raise ValueError("plain text input must contain a non-empty line")
    return True


def _command_timeout(server):
    """Seconds to wait for one local command or send request to reach upstream."""
    bot = getattr(server, "bot", None)
    for owner in (bot, server):
        args = getattr(owner, "args", None)
        value = getattr(args, "command_timeout", None)
        if value is None:
            value = getattr(owner, "command_timeout", None)
        if value is not None:
            return value
    return 10


def process_queued_command(server, body):
    if not isinstance(body, dict) or set(body) != {"line"} or not isinstance(body["line"], str):
        raise ValueError("expected an object containing only line")
    coro = server.bot.send_command(body["line"])
    try:
        future = asyncio.run_coroutine_threadsafe(coro, server.loop)
    except RuntimeError:
        coro.close()
        raise
    try:
        future.result(timeout=_command_timeout(server))
    except FutureTimeoutError as error:
        future.cancel()
        raise RuntimeError("IRC command timed out; delivery unknown") from error


def validate_send_body(body):
    if not isinstance(body, dict) or set(body) != {"target", "text"}:
        raise ValueError("expected an object containing only target and text")
    target, text = body["target"], body["text"]
    if not isinstance(target, str) or not target or any(
            char.isspace() or ord(char) < 32 or ord(char) == 127 for char in target):
        raise ValueError("target must be a non-empty single target")
    if not isinstance(text, str) or not text.strip() or any(
            ord(char) < 32 or ord(char) == 127 for char in text):
        raise ValueError("text must be a non-empty single line")
    if len(f"PRIVMSG {target} :{text}\r\n".encode("utf-8")) > LINE_LIMIT:
        raise ValueError("IRC line exceeds 512 bytes")
    return target, text


class Handler(WebFiles, BaseHTTPRequestHandler):
    server_version = "UkagakaIRC/1"
    service = "irc"

    def do_GET(self):
        if self.path == "/health":
            bot = getattr(self.server, "bot", None)
            connected = bool(bot is not None and bot.registered and bot.upstream is not None
                             and not bot.upstream.is_closing())
            body = {
                "service": "irc", "status": "running",
                "connected": connected,
                "nick": bot.nick if bot is not None else None,
                "channels": list(bot.joined.values()) if bot is not None else [],
                "away_pending": bool(bot is not None and bot.own_away_pending),
                "command_timeout": _command_timeout(self.server),
                "queue_pending": {
                    "command.txt": queue_pending_lines(self.server, "command.txt"),
                    "events": bot.events.qsize() if bot is not None else 0,
                },
            }
            body.update(health_tail(self.server))
            self.reply(200, body, cors=True)
        elif urlsplit(self.path).path == "/v1/state":
            bot = getattr(self.server, "bot", None)
            if bot is None:
                self.reply(503, {"error": "state unavailable"})
            else:
                self.reply(200, bot.state_snapshot())
        else:
            self.get_web_or_file()

    def do_POST(self):
        if not self.check_write_allowed():
            return
        if self.path.startswith("/files/"):
            self.write_file("append")
            return
        if self.path not in ("/v1/command", "/v1/send"):
            self.reply(404, {"error": "not found"})
            return
        future = None
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_BODY:
                raise ValueError("invalid Content-Length")
            body = json.loads(self.rfile.read(size))
            if self.path == "/v1/send":
                target, text = validate_send_body(body)
                bot = getattr(self.server, "bot", None)
                if bot is None or not getattr(bot, "registered", False):
                    self.reply(503, {"error": "IRC is not connected"})
                    return
                channel_name = bot._channel_name(target) if hasattr(bot, "_channel_name") else None
                if channel_name is not None and bot.fold(channel_name) not in bot.joined:
                    self.reply(400, {"error": "not joined to target channel"})
                    return
                coro = bot.send_command(f"PRIVMSG {target} :{text}", notify_hub=False)
            else:
                if not isinstance(body, dict) or set(body) != {"line"} or not isinstance(body["line"], str):
                    raise ValueError("expected an object containing only line")
                coro = self.server.bot.send_command(body["line"])
            try:
                future = asyncio.run_coroutine_threadsafe(coro, self.server.loop)
            except RuntimeError:
                coro.close()
                self.reply(502, {"error": "IRC command failed"})
                return
            future.result(timeout=_command_timeout(self.server))
        except (ValueError, UnicodeError) as error:
            self.reply(400, {"error": str(error)})
            return
        except FutureTimeoutError:
            if future is not None:
                future.cancel()
            self.reply(502, {"error": "IRC command timed out", "delivery": "unknown"})
            return
        except ConnectionError as error:
            if self.path == "/v1/send":
                self.reply(503, {"error": "IRC is not connected"})
            else:
                self.reply(502, {"error": str(error)})
            return
        except RuntimeError:
            self.reply(502, {"error": "IRC command failed"})
            return
        except OSError as error:
            report(LOG, error, "IRC command failed")
            self.reply(502, {"error": str(error)})
            return
        self.reply(200, {"status": "sent"})


class IRC:
    def __init__(self, args):
        self.args = args
        self.nick = args.nick
        self.upstream = None
        self.registered = False
        self.registering = False
        self.away = False
        self.caps_offered = ""
        self.casemapping = DEFAULT_CASEMAPPING
        self.chantypes = DEFAULT_CHANTYPES
        self.statusmsg = ""
        self.nicklen = DEFAULT_NICKLEN
        self.channel_modes = {}
        self.chanmodes = ""
        self.prefix_marks = list(PREFIX_MARKS)
        self.prefix_letters = set(PREFIX_LETTERS)
        self.mode_always_arg = set("beIk")
        self.mode_add_arg = {"l"}
        self.own_pending_joins = set()
        self.own_names = set()
        self.own_away_pending = False
        self.own_away_pending_since = None
        self.dms = {}
        self.dm_total = 0
        self.http_server = None
        self.own_mode_pending = False
        self.write_lock = asyncio.Lock()
        self.clients = set()
        self.joined = {}
        self.topics = {}
        self.members = {}
        self.member_modes = {}
        self.events = asyncio.Queue(maxsize=256)
        self.chat_log = None
        self._pending_join_names = {}
        self._invite_attempts = {}
        self._rejoin_tasks = {}
        self._rejoin_attempts = {}
        self._op_retake_attempts = set()
        self._op_retake_pending = set()
        self._join_waiters = {}
        auto = getattr(args, "auto", None) or []
        self.narutors = (load_narutors(getattr(args, "config_path", None))
                         if {"op", "join-invite"} & set(auto) else [])

    def fold(self, value):
        return irc_fold(value, self.casemapping)

    def _auto_enabled(self, name):
        return name in (getattr(self.args, "auto", None) or [])

    def _rejoin_delay(self):
        value = getattr(self.args, "rejoin_delay", 10)
        return 10.0 if value is None else float(value)

    def _rejoin_max_attempts(self):
        value = getattr(self.args, "rejoin_max_attempts", 5)
        return 5 if value is None else int(value)

    def _invite_cooldown(self):
        value = getattr(self.args, "invite_cooldown", 60)
        return 60.0 if value is None else float(value)

    def _trusted(self, nick):
        if not nick:
            return False
        folded = self.fold(nick)
        return any(self.fold(name) == folded
                   for name in getattr(self, "narutors", None) or [])

    def isupport_line(self, nick):
        tokens = []
        if self.chantypes:
            tokens.append(f"CHANTYPES={self.chantypes}")
        letters = "".join(letter for _, letter in self.prefix_marks)
        marks = "".join(mark for mark, _ in self.prefix_marks)
        if letters:
            tokens.append(f"PREFIX=({letters}){marks}")
        tokens.append(f"CASEMAPPING={self.casemapping}")
        tokens.append(f"NICKLEN={self.nicklen}")
        if self.statusmsg:
            tokens.append(f"STATUSMSG={self.statusmsg}")
        if self.chanmodes:
            tokens.append(f"CHANMODES={self.chanmodes}")
        return f":hub 005 {nick} " + " ".join(tokens) + " :are supported by this server"

    def _is_channel(self, name):
        return is_channel(name, self.chantypes)

    def _channel_name(self, target):
        if self._is_channel(target):
            return target
        stripped = target.lstrip(self.statusmsg) if self.statusmsg else target
        if stripped != target and self._is_channel(stripped):
            return stripped
        return None

    def _set_casemapping(self, value):
        new = value or DEFAULT_CASEMAPPING
        if new == self.casemapping:
            return
        old = self.casemapping
        marks = "".join(mark for mark, _ in self.prefix_marks)
        known_pending = {irc_fold(name, old): name
                         for name in getattr(self, "_pending_join_names", {}).values()}
        for name in getattr(self.args, "channel", None) or []:
            known_pending.setdefault(irc_fold(name, old), name)
        pending = [known_pending[key] for key in self.own_pending_joins
                   if key in known_pending]
        invite_attempts = list(getattr(self, "_invite_attempts", {}).values())
        rejoin_names = {}
        tracked = (set(getattr(self, "_rejoin_attempts", {}))
                   | set(getattr(self, "_rejoin_tasks", {}))
                   | set(getattr(self, "_op_retake_attempts", set()))
                   | set(getattr(self, "_op_retake_pending", set()))
                   | set(getattr(self, "_join_waiters", {})))
        for key in tracked:
            raw = getattr(self, "_pending_join_names", {}).get(key)
            if raw is None:
                raw = next((name for name in (getattr(self.args, "channel", None) or [])
                            if irc_fold(name, old) == key), None)
            if raw is not None:
                rejoin_names[key] = raw
        names_channels = [self.joined[key] for key in self.own_names if key in self.joined]
        new_joined = {irc_fold(name, new): name for name in self.joined.values()}
        new_topics = {irc_fold(self.joined.get(key, key), new): topic
                      for key, topic in self.topics.items()}
        new_channel_modes = {irc_fold(self.joined.get(key, key), new): modes
                             for key, modes in self.channel_modes.items()}
        new_members = {}
        new_member_modes = {}
        for key, members in self.members.items():
            raw_channel = self.joined.get(key, key)
            new_key = irc_fold(raw_channel, new)
            new_members[new_key] = {irc_fold(display.lstrip(marks), new): display
                                    for display in members.values()}
            new_modes = {}
            for folded_nick, held in self.member_modes.get(key, {}).items():
                display = members.get(folded_nick)
                bare = display.lstrip(marks) if display else folded_nick
                new_modes[irc_fold(bare, new)] = held
            new_member_modes[new_key] = new_modes
        self.casemapping = new
        self.joined = new_joined
        self.topics = new_topics
        self.channel_modes = new_channel_modes
        self.members = new_members
        self.member_modes = new_member_modes
        self._pending_join_names = {irc_fold(name, new): name for name in pending}
        self.own_pending_joins = set(self._pending_join_names)
        self.own_names = {irc_fold(name, new) for name in names_channels}
        self.dms = {irc_fold(entry["peer"], new): entry for entry in self.dms.values()}
        self._invite_attempts = {irc_fold(raw, new): (raw, moment)
                                 for raw, moment in invite_attempts}
        self._rejoin_attempts = {irc_fold(rejoin_names[key], new): value
                                 for key, value in getattr(self, "_rejoin_attempts", {}).items()
                                 if key in rejoin_names}
        self._rejoin_tasks = {irc_fold(rejoin_names[key], new): value
                              for key, value in getattr(self, "_rejoin_tasks", {}).items()
                              if key in rejoin_names}
        self._join_waiters = {irc_fold(rejoin_names[key], new): value
                              for key, value in getattr(self, "_join_waiters", {}).items()
                              if key in rejoin_names}
        self._op_retake_attempts = {irc_fold(rejoin_names[key], new)
                                    for key in getattr(self, "_op_retake_attempts", set())
                                    if key in rejoin_names}
        self._op_retake_pending = {irc_fold(rejoin_names[key], new)
                                   for key in getattr(self, "_op_retake_pending", set())
                                   if key in rejoin_names}

    async def send_upstream(self, line):
        if "\r" in line or "\n" in line or "\x00" in line:
            raise ValueError("IRC line contains a delimiter")
        data = (line + "\r\n").encode("utf-8")
        if len(data) > LINE_LIMIT:
            raise ValueError("IRC line exceeds 512 bytes")
        async with self.write_lock:
            if self.upstream is None or self.upstream.is_closing():
                raise ConnectionError("IRC is not connected")
            self.upstream.write(data)
            await self.upstream.drain()

    async def _send_join(self, channel):
        key = self.fold(channel)
        self.own_pending_joins.add(key)
        self._pending_join_names[key] = channel
        await self.send_upstream(f"JOIN {channel}")

    def _resolve_join_waiter(self, key, success):
        waiter = self._join_waiters.pop(key, None)
        if waiter is not None and not waiter.done():
            waiter.set_result(success)

    def sasl_password(self):
        env = getattr(self.args, "sasl_password_env", None)
        if not env:
            return None
        password = os.environ.get(env)
        if not password or any(c in password for c in "\r\n\x00"):
            return None
        return password

    async def refresh_away(self):
        if not self.registered:
            return
        timeout = getattr(self.args, "away_timeout", AWAY_PENDING_TIMEOUT) or AWAY_PENDING_TIMEOUT
        if self.own_away_pending and self.own_away_pending_since is not None \
                and time.monotonic() - self.own_away_pending_since > timeout:
            LOG.warning("305/306 for automatic AWAY did not arrive within %ss; "
                        "clearing the pending state (AWAY is not resent)", timeout)
            self.own_away_pending = False
            self.own_away_pending_since = None
        want = not self.clients
        if want == self.away or self.own_away_pending:
            return
        self.own_away_pending = True
        self.own_away_pending_since = time.monotonic()
        try:
            await self.send_upstream("AWAY :No clients connected" if want else "AWAY")
        except (OSError, ValueError):
            self.own_away_pending = False
            self.own_away_pending_since = None

    @staticmethod
    def _ctcp_action(text):
        if text.startswith("\x01ACTION ") and text.endswith("\x01") and len(text) >= 9:
            return text[8:-1]
        return None

    def record_dm(self, peer, nick, text, own, action=False):
        """Keep one private message in memory only (never in a file)."""
        if not peer or not text.strip():
            return
        key = self.fold(peer)
        entry = self.dms.setdefault(key, {"peer": peer, "messages": []})
        entry["peer"] = peer
        entry["messages"].append({
            "time": datetime.now().strftime("%H:%M:%S"),
            "nick": nick, "text": text, "own": bool(own), "action": bool(action),
        })
        self.dm_total += 1
        while len(entry["messages"]) > DM_PER_PEER_LIMIT:
            entry["messages"].pop(0)
            self.dm_total -= 1
        while self.dm_total > DM_TOTAL_LIMIT:
            oldest_key = next((k for k, value in self.dms.items() if value["messages"]), None)
            if oldest_key is None:
                break
            self.dms[oldest_key]["messages"].pop(0)
            self.dm_total -= 1
            if not self.dms[oldest_key]["messages"]:
                del self.dms[oldest_key]

    def state_snapshot(self):
        """Thread-safe copy of the IRC state for GET /v1/state.

        Writers run on the asyncio loop thread; copy each container with
        list() first so the HTTP thread never walks a changing dict.
        """
        connected = bool(self.registered and self.upstream is not None
                         and not self.upstream.is_closing())
        pending_names = list(self.own_names)
        marks = "".join(mark for mark, _ in self.prefix_marks)
        channels = []
        for key, name in list(self.joined.items()):
            members = []
            for display in list(self.members.get(key, {}).values()):
                bare = display.lstrip(marks)
                mark = display[:len(display) - len(bare)] if bare != display else ""
                members.append({"nick": bare, "mark": mark})
            channels.append({
                "name": name,
                "topic": self.topics.get(key, ""),
                "names_pending": key in pending_names,
                "members": members,
                "log_file": self.chat_log.log_name(name) if self.chat_log is not None else None,
            })
        dms = []
        for entry in list(self.dms.values()):
            dms.append({
                "peer": entry["peer"],
                "messages": [dict(message) for message in list(entry["messages"])],
            })
        return {"nick": self.nick, "connected": connected,
                "channels": channels, "dms": dms}

    async def send_command(self, line, exclude=None, notify_hub=True):
        prefix, command, params = parse_line(line)
        if prefix:
            raise ValueError("client prefixes are not allowed")
        if len(params) > 15:
            raise ValueError("too many IRC parameters")
        if not self.registered:
            raise ConnectionError("IRC is not connected")
        own_mode_query = exclude is None and command == "MODE" and len(params) == 1 \
            and self.fold(params[0]) == self.fold(self.nick)
        await self.send_upstream(strip_tags(line))
        if own_mode_query:
            self.own_mode_pending = True
        if command == "PRIVMSG" and len(params) >= 2:
            channel_name = self._channel_name(params[0])
            if self.chat_log is not None and channel_name is not None \
                    and self.fold(channel_name) in self.joined:
                text = params[1]
                if text.startswith("\x01ACTION ") and text.endswith("\x01"):
                    self.chat_log.post(channel_name, f"* {self.nick} {text[8:-1]}")
                elif not text.startswith("\x01"):
                    self.chat_log.post(channel_name, f"<{self.nick}> {text}")
            if channel_name is None:
                action = self._ctcp_action(params[1])
                if action is not None:
                    self.record_dm(params[0], self.nick, action, True, action=True)
                elif not params[1].startswith("\x01"):
                    self.record_dm(params[0], self.nick, params[1], True)
            await self.broadcast(
                f":{self.nick}!{self.args.username}@hub PRIVMSG {params[0]} :{params[1]}",
                exclude=exclude,
            )
            if notify_hub and not params[1].startswith("\x01"):
                self.enqueue_event(
                    self.nick, channel_name or params[0], params[1],
                    channel_name is None, own=True,
                )
        elif command == "NOTICE" and len(params) >= 2:
            channel_name = self._channel_name(params[0])
            if self.chat_log is not None and channel_name is not None \
                    and self.fold(channel_name) in self.joined and not params[1].startswith("\x01"):
                self.chat_log.post(channel_name, f"-{self.nick}- {params[1]}")
            await self.broadcast(
                f":{self.nick}!{self.args.username}@hub NOTICE {params[0]} :{params[1]}",
                exclude=exclude,
            )

    async def broadcast(self, line, exclude=None):
        for writer in tuple(self.clients):
            if writer is exclude:
                continue
            try:
                if writer.transport.get_write_buffer_size() > 65536:
                    SERVER.warning("IRC client is too slow; disconnecting")
                    self.clients.discard(writer)
                    writer.close()
                    continue
                writer.write((line + "\r\n").encode("utf-8"))
            except (OSError, RuntimeError) as error:
                SERVER.warning("IRC client write failed: %s", error)
                self.clients.discard(writer)
                writer.close()

    def enqueue_event(self, nickname, target, text, private, own=False):
        if not self.args.use_hub or not text.strip():
            return
        try:
            self.events.put_nowait({
                "nickname": nickname, "target": target,
                "text": text, "private": private, "own": own,
            })
        except asyncio.QueueFull:
            LOG.error("HUB event queue full; dropping IRC message")

    async def event_sender(self):
        while True:
            event = await self.events.get()
            try:
                await asyncio.to_thread(post_event, self.args.hub_url, event,
                                        self.args.hub_timeout)
            except PeerError as error:
                if self.http_server is not None:
                    note_health(self.http_server, False, error)
                report(LOG, error, "Message not retried")
            else:
                if self.http_server is not None:
                    note_health(self.http_server, True)
            finally:
                self.events.task_done()

    def update_state(self, prefix, command, params):
        speaker = prefix.split("!", 1)[0]
        if command == "001" and params:
            self.nick = params[0]
            self.registered = True
        elif command == "JOIN" and params:
            channel = params[0]
            key = self.fold(channel)
            if self.fold(speaker) == self.fold(self.nick):
                self.joined[key] = channel
            self.members.setdefault(key, {})[self.fold(speaker)] = speaker
            self.member_modes.setdefault(key, {}).setdefault(self.fold(speaker), set())
        elif command == "PART" and params:
            key = self.fold(params[0])
            self.members.get(key, {}).pop(self.fold(speaker), None)
            self.member_modes.get(key, {}).pop(self.fold(speaker), None)
            if self.fold(speaker) == self.fold(self.nick):
                self.joined.pop(key, None)
                self.members.pop(key, None)
                self.member_modes.pop(key, None)
                self.topics.pop(key, None)
                self.channel_modes.pop(key, None)
        elif command == "KICK" and len(params) >= 2:
            key = self.fold(params[0])
            self.members.get(key, {}).pop(self.fold(params[1]), None)
            self.member_modes.get(key, {}).pop(self.fold(params[1]), None)
            if self.fold(params[1]) == self.fold(self.nick):
                self.joined.pop(key, None)
                self.members.pop(key, None)
                self.member_modes.pop(key, None)
                self.topics.pop(key, None)
                self.channel_modes.pop(key, None)
        elif command in ("QUIT", "NICK"):
            for key, members in self.members.items():
                old = members.pop(self.fold(speaker), None)
                held = self.member_modes.get(key, {}).pop(self.fold(speaker), None)
                if old and command == "NICK" and params:
                    mark = ""
                    if held:
                        mark = next((m for m, letter in self.prefix_marks if letter in held), "")
                    members[self.fold(params[0])] = mark + params[0]
                    if held is not None:
                        self.member_modes.setdefault(key, {})[self.fold(params[0])] = held
            if command == "NICK" and params and self.fold(speaker) == self.fold(self.nick):
                self.nick = params[0]
            if command == "QUIT" and self.fold(speaker) == self.fold(self.nick):
                self.joined.clear()
                self.members.clear()
                self.member_modes.clear()
                self.topics.clear()
                self.channel_modes.clear()
        elif command == "MODE" and len(params) >= 2 and self._is_channel(params[0]):
            key = self.fold(params[0])
            held_modes = set(self.channel_modes.get(key, set()))
            adding = True
            for letter in params[1]:
                if letter == "+":
                    adding = True
                elif letter == "-":
                    adding = False
                elif adding:
                    held_modes.add(letter)
                else:
                    held_modes.discard(letter)
            self.channel_modes[key] = held_modes
            members = self.members.get(key)
            if members is not None:
                modes = self.member_modes.setdefault(key, {})
                adding = True
                args = iter(params[2:])
                for letter in params[1]:
                    if letter == "+":
                        adding = True
                    elif letter == "-":
                        adding = False
                    elif letter in self.prefix_letters:
                        nick = next(args, None)
                        if nick is None:
                            break
                        folded = self.fold(nick)
                        if folded in members:
                            held = modes.setdefault(folded, set())
                            if adding:
                                held.add(letter)
                            else:
                                held.discard(letter)
                            mark = next((m for m, mode in self.prefix_marks if mode in held), "")
                            marks = "".join(m for m, _ in self.prefix_marks)
                            members[folded] = mark + members[folded].lstrip(marks)
                    elif letter in self.mode_always_arg \
                            or (letter in self.mode_add_arg and adding):
                        next(args, None)
        elif command == "353" and len(params) >= 4:
            key = self.fold(params[2])
            members = self.members.setdefault(key, {})
            modes = self.member_modes.setdefault(key, {})
            marks = "".join(mark for mark, _ in self.prefix_marks)
            mark_to_letter = dict(self.prefix_marks)
            for name in params[3].split():
                bare = name.lstrip(marks)
                if not bare:
                    continue
                folded = self.fold(bare)
                # A NAMES reply restates each member's prefixes, so replace
                # instead of unioning with possibly stale modes.
                held = {mark_to_letter[char]
                        for char in name[:len(name) - len(bare)]
                        if char in mark_to_letter}
                modes[folded] = held
                mark = next((m for m, letter in self.prefix_marks if letter in held), "")
                members[folded] = mark + bare
        elif command == "332" and len(params) >= 3:
            if params[2]:
                self.topics[self.fold(params[1])] = params[2]
            else:
                self.topics.pop(self.fold(params[1]), None)
        elif command == "TOPIC" and len(params) >= 2:
            if params[1]:
                self.topics[self.fold(params[0])] = params[1]
            else:
                self.topics.pop(self.fold(params[0]), None)
        elif command == "331" and len(params) >= 2:
            self.topics.pop(self.fold(params[1]), None)
        elif command == "305":
            self.away = False
        elif command == "306":
            self.away = True
        elif command == "005" and params:
            for token in params[1:]:
                if token == "-CHANMODES":
                    self.mode_always_arg = set("beIk")
                    self.mode_add_arg = {"l"}
                    self.chanmodes = ""
                elif token.startswith("CHANMODES="):
                    self.chanmodes = token[len("CHANMODES="):]
                    groups = token[len("CHANMODES="):].split(",")
                    if len(groups) >= 4:
                        self.mode_always_arg = set(groups[0] + groups[1])
                        self.mode_add_arg = set(groups[2])
                elif token == "-PREFIX":
                    self.prefix_marks = list(PREFIX_MARKS)
                    self.prefix_letters = set(PREFIX_LETTERS)
                elif token.startswith("PREFIX="):
                    value = token[len("PREFIX="):]
                    close = value.find(")")
                    if value.startswith("(") and close > 0:
                        letters = value[1:close]
                        mark_chars = value[close + 1:]
                        if len(mark_chars) == len(letters):
                            self.prefix_marks = list(zip(mark_chars, letters))
                            self.prefix_letters = set(letters)
                elif token == "-CASEMAPPING":
                    self._set_casemapping(DEFAULT_CASEMAPPING)
                elif token.startswith("CASEMAPPING="):
                    self._set_casemapping(token[len("CASEMAPPING="):].lower())
                elif token == "-CHANTYPES":
                    self.chantypes = DEFAULT_CHANTYPES
                elif token.startswith("CHANTYPES="):
                    self.chantypes = token[len("CHANTYPES="):]
                elif token == "-NICKLEN":
                    self.nicklen = DEFAULT_NICKLEN
                elif token.startswith("NICKLEN="):
                    try:
                        nicklen = int(token[len("NICKLEN="):])
                    except ValueError:
                        nicklen = 0
                    if nicklen > 0:
                        self.nicklen = nicklen
                elif token == "-STATUSMSG":
                    self.statusmsg = ""
                elif token.startswith("STATUSMSG="):
                    self.statusmsg = token[len("STATUSMSG="):]

    def log_upstream(self, prefix, command, params):
        """Record one upstream line in the channel log, in mIRC style.

        Runs before update_state, so membership still describes the moment
        the line arrived (a QUIT, for example, is logged to every channel
        the speaker was in).
        """
        log = self.chat_log
        if log is None:
            return
        nick = prefix.split("!", 1)[0]
        userhost = prefix.split("!", 1)[1] if "!" in prefix else ""
        if command == "JOIN" and params:
            if self.fold(nick) == self.fold(self.nick):
                log.start(params[0])
            elif self.fold(params[0]) in self.joined:
                log.post(params[0], f"* {nick} ({userhost}) has joined {params[0]}")
            return
        if command in ("QUIT", "NICK") and params is not None:
            for key, members in self.members.items():
                if self.fold(nick) not in members:
                    continue
                channel = self.joined.get(key)
                if channel is None:
                    continue
                if command == "QUIT":
                    reason = params[0] if params else ""
                    log.post(channel, f"* {nick} ({userhost}) Quit (Quit: {reason})")
                elif params:
                    log.post(channel, f"* {nick} is now known as {params[0]}")
            return
        channel_name = self._channel_name(params[0]) if params else None
        if channel_name is None or self.fold(channel_name) not in self.joined:
            return
        channel, text = channel_name, params[1] if len(params) >= 2 else ""
        if command == "PRIVMSG" and len(params) >= 2:
            if text.startswith("\x01ACTION ") and text.endswith("\x01"):
                log.post(channel, f"* {nick} {text[8:-1]}")
            elif not text.startswith("\x01"):
                log.post(channel, f"<{nick}> {text}")
        elif command == "NOTICE" and len(params) >= 2 and not text.startswith("\x01"):
            log.post(channel, f"-{nick}- {text}")
        elif command == "PART":
            if self.fold(nick) == self.fold(self.nick):
                log.close(channel)
            else:
                line = f"* {nick} ({userhost}) has left {channel}"
                if len(params) >= 2:
                    line += f" ({params[1]})"
                log.post(channel, line)
        elif command == "KICK" and len(params) >= 2:
            if self.fold(params[1]) == self.fold(self.nick):
                log.close(channel)
            else:
                line = f"* {nick} has kicked {params[1]} from {channel}"
                if len(params) >= 3:
                    line += f" ({params[2]})"
                log.post(channel, line)
        elif command == "TOPIC" and len(params) >= 2:
            log.post(channel, f"* {nick} changes topic to '{params[1]}'")
        elif command == "MODE" and len(params) >= 2:
            log.post(channel, f"* {nick} sets mode: {' '.join(params[1:])}")

    def _schedule_rejoin(self, channel):
        if not self._auto_enabled("rejoin"):
            return
        max_attempts = self._rejoin_max_attempts()
        if max_attempts <= 0:
            return
        key = self.fold(channel)
        matched = next((name for name in (getattr(self.args, "channel", None) or [])
                        if self.fold(name) == key), None)
        if matched is None:
            return
        current = self._rejoin_tasks.get(key)
        if current is not None and not current.done():
            return
        if self._rejoin_attempts.get(key, 0) >= max_attempts:
            LOG.warning("Automatic rejoin to %s stopped after %d attempt(s) on this connection",
                        matched, max_attempts)
            return
        self._rejoin_tasks[key] = asyncio.create_task(self._rejoin_loop(matched))

    async def _rejoin_loop(self, channel):
        key = self.fold(channel)
        max_attempts = self._rejoin_max_attempts()
        base_delay = self._rejoin_delay()
        try:
            while self._rejoin_attempts.get(key, 0) < max_attempts:
                sent = self._rejoin_attempts.get(key, 0)
                delay = min(base_delay * (2 ** min(sent, 30)), max(base_delay, REJOIN_MAX_DELAY))
                if delay > 0:
                    await asyncio.sleep(delay)
                if key in self.joined or key in self.own_pending_joins:
                    break
                waiter = asyncio.get_running_loop().create_future()
                self._join_waiters[key] = waiter
                try:
                    await self._send_join(channel)
                except (OSError, ValueError) as error:
                    self._join_waiters.pop(key, None)
                    self.own_pending_joins.discard(key)
                    self._pending_join_names.pop(key, None)
                    LOG.warning("Automatic rejoin to %s could not be sent: %s", channel, error)
                    break
                self._rejoin_attempts[key] = self._rejoin_attempts.get(key, 0) + 1
                if await waiter:
                    break
                if self._rejoin_attempts.get(key, 0) >= max_attempts:
                    LOG.warning("Automatic rejoin to %s gave up after %d attempt(s)",
                                channel, max_attempts)
                    break
        finally:
            if self._rejoin_tasks.get(key) is asyncio.current_task():
                self._rejoin_tasks.pop(key, None)
            self._join_waiters.pop(key, None)

    async def _maybe_join_invite(self, inviter, channel):
        if not self._auto_enabled("join-invite"):
            return
        if not inviter or self.fold(inviter) == self.fold(self.nick):
            return
        if not self._is_channel(channel) or not self._trusted(inviter):
            return
        key = self.fold(channel)
        if key in self.joined or key in self.own_pending_joins:
            return
        moment = time.monotonic()
        last = self._invite_attempts.get(key)
        if last is not None and moment - last[1] < self._invite_cooldown():
            return
        self._invite_attempts[key] = (channel, moment)
        try:
            await self._send_join(channel)
        except (OSError, ValueError) as error:
            self.own_pending_joins.discard(key)
            self._pending_join_names.pop(key, None)
            LOG.warning("Automatic join of invited channel %s could not be sent: %s",
                        channel, error)

    async def _maybe_auto_op(self, joiner, channel):
        if not self._auto_enabled("op"):
            return
        if not joiner or self.fold(joiner) == self.fold(self.nick):
            return
        if not self._is_channel(channel) or not self._trusted(joiner):
            return
        key = self.fold(channel)
        if key not in self.joined:
            return
        if "o" not in self.member_modes.get(key, {}).get(self.fold(self.nick), set()):
            return
        if "o" in self.member_modes.get(key, {}).get(self.fold(joiner), set()):
            return
        try:
            await self.send_upstream(f"MODE {channel} +o {joiner}")
        except (OSError, ValueError) as error:
            LOG.warning("Automatic op for %s in %s could not be sent: %s", joiner, channel, error)

    async def _maybe_op_retake(self, channel):
        if not self._auto_enabled("op-retake"):
            return
        if not channel or not self._is_channel(channel):
            return
        matched = next((name for name in (getattr(self.args, "channel", None) or [])
                        if self.fold(name) == self.fold(channel)), None)
        if matched is None:
            return
        key = self.fold(matched)
        attempts = getattr(self, "_op_retake_attempts", None)
        if attempts is None:
            attempts = self._op_retake_attempts = set()
        pending = getattr(self, "_op_retake_pending", None)
        if pending is None:
            pending = self._op_retake_pending = set()
        if key not in self.joined:
            if key not in pending:
                attempts.discard(key)
            return
        if key in self.own_names:
            return
        members = self.members.get(key, {})
        bot_key = self.fold(self.nick)
        if bot_key not in members:
            return
        if any(folded != bot_key for folded in members):
            attempts.discard(key)
            return
        if "o" in self.member_modes.get(key, {}).get(bot_key, set()):
            attempts.discard(key)
            return
        if key in attempts:
            return
        attempts.add(key)
        pending.add(key)
        try:
            await self.send_upstream(f"PART {matched}")
            await self._send_join(matched)
        except (OSError, ValueError) as error:
            pending.discard(key)
            self.own_pending_joins.discard(key)
            self._pending_join_names.pop(key, None)
            LOG.warning("Automatic op retake in %s could not be sent: %s", matched, error)
            return
        LOG.info("Retaking op in %s: left and rejoined as the only member", matched)

    async def _bot_business(self, prefix, command, params):
        try:
            speaker = prefix.split("!", 1)[0]
            if command == "KICK" and len(params) >= 2 \
                    and self.fold(params[1]) == self.fold(self.nick):
                self._schedule_rejoin(params[0])
            elif command == "INVITE" and len(params) >= 2:
                await self._maybe_join_invite(speaker, params[1])
            elif command == "JOIN" and params:
                await self._maybe_auto_op(speaker, params[0])
            if command == "JOIN" and params \
                    and self.fold(speaker) != self.fold(self.nick):
                await self._maybe_op_retake(params[0])
            elif command == "PART" and params:
                await self._maybe_op_retake(params[0])
            elif command == "QUIT":
                for channel in list(self.joined.values()):
                    await self._maybe_op_retake(channel)
            elif command == "KICK" and params:
                await self._maybe_op_retake(params[0])
            elif command == "MODE" and params and self._is_channel(params[0]):
                await self._maybe_op_retake(params[0])
            elif command == "366" and len(params) >= 2:
                await self._maybe_op_retake(params[1])
        except (OSError, ValueError) as error:
            LOG.warning("Automatic BOT feature failed for %s: %s", command, error)

    async def handle_upstream(self, line):
        if not line.strip():
            return
        prefix, command, params = parse_line(line)
        self.log_upstream(prefix, command, params)
        self.update_state(prefix, command, params)
        if command == "ERROR":
            LOG.warning("IRC server sent ERROR: %s; closing upstream",
                        params[-1] if params else "")
            if self.upstream is not None:
                self.upstream.close()
            return
        if command == "PING":
            token = params[-1] if params else ""
            if token:
                await self.send_upstream(f"PONG :{token}")
            return
        if command == "001":
            LOG.info("IRC registered as %s", self.nick)
            channels = getattr(self.args, "channel", None) or []
            for channel in channels:
                await self._send_join(channel)
            await self.refresh_away()
            return
        if command in ("432", "433") and not self.registered:
            if len(self.nick) >= self.nicklen:
                raise ConnectionError("nickname exceeds NICKLEN; reconnecting")
            self.nick += "_"
            CLIENT.warning("IRC nickname in use; trying %s", self.nick)
            await self.send_upstream(f"NICK {self.nick}")
            return
        if command == "PONG":
            token = params[-1] if params else ""
            if token:
                await self.broadcast(f":hub PONG hub :{token}")
            return
        if command == "CAP":
            sub = params[1].upper() if len(params) >= 2 else ""
            caps = params[-1] if params else ""
            if sub == "LS":
                self.caps_offered = (self.caps_offered + " " + caps).strip()
                if not (len(params) >= 3 and params[2] == "*"):
                    tokens = self.caps_offered.split()
                    offered = {token.split("=", 1)[0] for token in tokens}
                    sasl_token = next(
                        (token for token in tokens
                         if token == "sasl" or token.startswith("sasl=")), None)
                    plain_ok = sasl_token == "sasl" or (
                        sasl_token is not None
                        and "PLAIN" in {mech.strip().upper()
                                        for mech in sasl_token[5:].split(",")})
                    if "sasl" in offered and plain_ok and self.sasl_password() is not None:
                        await self.send_upstream("CAP REQ :sasl")
                    else:
                        if "sasl" in offered and not plain_ok:
                            CLIENT.warning("SASL PLAIN is not advertised; continuing without SASL")
                        await self.send_upstream("CAP END")
            elif sub == "ACK":
                if "sasl" in caps.split():
                    await self.send_upstream("AUTHENTICATE PLAIN")
            elif sub == "NAK":
                await self.send_upstream("CAP END")
            return
        if command == "AUTHENTICATE":
            if params and params[0] == "+":
                password = self.sasl_password()
                if password is not None:
                    account = getattr(self.args, "sasl_account", None) or self.nick
                    raw = f"{account}\x00{account}\x00{password}".encode("utf-8")
                    encoded = base64.b64encode(raw).decode("ascii")
                    while len(encoded) > 400:
                        await self.send_upstream(f"AUTHENTICATE {encoded[:400]}")
                        encoded = encoded[400:]
                    await self.send_upstream(f"AUTHENTICATE {encoded}")
                    if len(encoded) == 400:
                        await self.send_upstream("AUTHENTICATE +")
            return
        if command in ("900", "901", "902", "903", "904", "905", "906", "907", "908"):
            if command == "903":
                LOG.info("SASL authentication succeeded")
                await self.send_upstream("CAP END")
            elif command in ("902", "904", "905", "906", "907", "908"):
                CLIENT.warning("SASL authentication failed: %s", command)
                await self.send_upstream("CAP END")
            return
        if command == "421" and len(params) >= 2 and params[1].upper() == "CAP":
            return
        if command == "410":
            await self.send_upstream("CAP END")
            return
        if command in ("002", "003", "004", "005", "010"):
            return
        if self.registering and command in ("372", "375", "376", "422"):
            if command in ("376", "422"):
                self.registering = False
            return
        if command.isdigit() and command.startswith(("4", "5")):
            CLIENT.warning("IRC server reported error %s", command)
        if command == "JOIN" and params:
            sender = prefix.split("!", 1)[0]
            key = self.fold(params[0])
            if self.fold(sender) == self.fold(self.nick) and key in self.own_pending_joins:
                self.own_pending_joins.discard(key)
                self._pending_join_names.pop(key, None)
                self.own_names.add(key)
                pending_retake = getattr(self, "_op_retake_pending", None)
                if pending_retake is not None:
                    pending_retake.discard(key)
                self._resolve_join_waiter(key, True)
        if command == "353" and len(params) >= 4 and self.fold(params[2]) in self.own_names:
            return
        if command == "366" and len(params) >= 2 and self.fold(params[1]) in self.own_names:
            self.own_names.discard(self.fold(params[1]))
            await self._maybe_op_retake(params[1])
            return
        if command in ("403", "405", "471", "473", "474", "475") and len(params) >= 2 \
                and self.fold(params[1]) in self.own_pending_joins:
            failed_key = self.fold(params[1])
            self.own_pending_joins.discard(failed_key)
            self._pending_join_names.pop(failed_key, None)
            pending_retake = getattr(self, "_op_retake_pending", None)
            if pending_retake is not None:
                pending_retake.discard(failed_key)
            self._resolve_join_waiter(failed_key, False)
            return
        if command in ("305", "306") and self.own_away_pending:
            self.own_away_pending = False
            self.own_away_pending_since = None
            await self.refresh_away()
            return
        if command == "221" and self.own_mode_pending:
            self.own_mode_pending = False
            return
        await self.broadcast(strip_tags(line))
        await self._bot_business(prefix, command, params)
        if command == "PRIVMSG" and len(params) >= 2:
            nick = prefix.split("!", 1)[0]
            target, text = params[0], params[1]
            channel_name = self._channel_name(target)
            if nick and self.fold(nick) != self.fold(self.nick):
                if channel_name is None:
                    action = self._ctcp_action(text)
                    if action is not None:
                        self.record_dm(nick, nick, action, False, action=True)
                    elif not text.startswith("\x01"):
                        self.record_dm(nick, nick, text, False)
                if not text.startswith("\x01"):
                    self.enqueue_event(nick, channel_name or target, text, channel_name is None)

    async def quit_upstream(self, reader):
        try:
            await asyncio.wait_for(self.send_upstream("QUIT :Shutting down"), 2)
            # Keep reading so the server's reply and TLS close_notify are consumed.
            async with asyncio.timeout(3):
                while await reader.readline():
                    pass
        except (OSError, ValueError, TimeoutError, asyncio.LimitOverrunError) as error:
            LOG.info("IRC QUIT did not complete cleanly: %s", error)

    async def run_upstream(self):
        delay = 1
        while True:
            reader = None
            try:
                context = ssl.create_default_context() if self.args.tls else None
                async with asyncio.timeout(getattr(self.args, "connect_timeout", 15)):
                    with peer("IRC", f"{self.args.server}:{self.args.port}", "connect failed"):
                        reader, writer = await asyncio.open_connection(
                            self.args.server, self.args.port, ssl=context,
                            server_hostname=self.args.server if context else None,
                            limit=LINE_LIMIT + CLIENT_TAG_EXTRA + 2,
                        )
                self.upstream = writer
                self.registering = True
                self.caps_offered = ""
                self.nick = self.args.nick
                if self.args.password_env:
                    password = os.environ.get(self.args.password_env)
                    if not password or any(c in password for c in "\r\n\x00"):
                        raise ValueError("IRC password environment variable missing or invalid")
                    await self.send_upstream("PASS :" + password)
                await self.send_upstream("CAP LS 302")
                await self.send_upstream("NICK " + self.nick)
                await self.send_upstream(f"USER {self.args.username} 0 * :{self.args.realname}")
                LOG.info("Connected to IRC %s:%d", self.args.server, self.args.port)
                ping_sent = False
                while True:
                    try:
                        raw = await asyncio.wait_for(reader.readline(), PING_INTERVAL)
                    except TimeoutError:
                        if ping_sent:
                            raise ConnectionError("IRC server not responding")
                        await self.send_upstream(f"PING :{self.args.server}")
                        ping_sent = True
                        continue
                    except asyncio.LimitOverrunError as error:
                        raise ValueError("invalid or oversized IRC line") from error
                    if not raw:
                        raise ConnectionError("IRC connection closed")
                    ping_sent = False
                    if not raw.endswith(b"\n") or line_too_long(raw, CLIENT_TAG_EXTRA):
                        raise ValueError("invalid or oversized IRC line")
                    await self.handle_upstream(decode_line(raw))
                    if self.registered:
                        delay = 1
            except (PeerError, OSError, ValueError, asyncio.LimitOverrunError) as error:
                CLIENT.warning("IRC connection ended: %s; retrying in %ds", error, delay)
            finally:
                if self.chat_log is not None:
                    self.chat_log.close_all()
                self.registered = False
                self.registering = False
                self.away = False
                self.own_pending_joins.clear()
                self.own_names.clear()
                self.own_away_pending = False
                self.own_away_pending_since = None
                self.own_mode_pending = False
                self.joined.clear()
                self.members.clear()
                self.member_modes.clear()
                self.topics.clear()
                self.channel_modes.clear()
                self.casemapping = DEFAULT_CASEMAPPING
                self.chantypes = DEFAULT_CHANTYPES
                self.statusmsg = ""
                self.nicklen = DEFAULT_NICKLEN
                self.prefix_marks = list(PREFIX_MARKS)
                self.prefix_letters = set(PREFIX_LETTERS)
                self.mode_always_arg = set("beIk")
                self.mode_add_arg = {"l"}
                self.chanmodes = ""
                for task in list(self._rejoin_tasks.values()):
                    task.cancel()
                if self._rejoin_tasks:
                    await asyncio.gather(*self._rejoin_tasks.values(), return_exceptions=True)
                self._rejoin_tasks.clear()
                self._rejoin_attempts.clear()
                self._op_retake_attempts.clear()
                self._op_retake_pending.clear()
                self._invite_attempts.clear()
                self._join_waiters.clear()
                self._pending_join_names.clear()
                if self.upstream:
                    if reader is not None and not self.upstream.is_closing():
                        await self.quit_upstream(reader)
                    self.upstream.close()
                    try:
                        await self.upstream.wait_closed()
                    except OSError as error:
                        CLIENT.warning("IRC connection close failed: %s", error)
                    self.upstream = None
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def show_channel(self, writer, channel):
        key = self.fold(channel)
        writer.write(f":{self.nick}!{self.args.username}@hub JOIN :{channel}\r\n".encode())
        if self.topics.get(key):
            writer.write(f":hub 332 {self.nick} {channel} :{self.topics[key]}\r\n".encode())
        held_modes = self.channel_modes.get(key, set())
        symbol = "@" if "s" in held_modes else "*" if "p" in held_modes else "="
        prefix = f":hub 353 {self.nick} {symbol} {channel} :"
        names = list(self.members.get(key, {}).values()) or [self.nick]
        lines = []
        current = None
        for name in names:
            candidate = name if current is None else current + " " + name
            if current is None or len((prefix + candidate + "\r\n").encode("utf-8")) <= LINE_LIMIT:
                current = candidate
            else:
                lines.append(current)
                current = name
        if current is not None:
            lines.append(current)
        for names_line in lines:
            writer.write(f"{prefix}{names_line}\r\n".encode())
        writer.write(f":hub 366 {self.nick} {channel} :End of /NAMES list.\r\n".encode())
        await writer.drain()

    async def client_session(self, reader, writer):
        requested_nick = ""
        user_seen = False
        registered = False
        cap_wait = False
        quit_reason = ""

        async def send(line):
            writer.write((line + "\r\n").encode("utf-8"))
            await writer.drain()

        try:
            while True:
                raw = await reader.readline()
                if not raw:
                    break
                if not raw.endswith(b"\n") or line_too_long(raw, SERVER_TAG_EXTRA):
                    await send("ERROR :Invalid or oversized IRC line")
                    break
                line = decode_line(raw)
                if not line.strip():
                    continue
                try:
                    prefix, command, params = parse_line(line)
                except ValueError:
                    await send("ERROR :Invalid IRC line")
                    break
                if prefix:
                    await send("ERROR :Client prefixes are not allowed")
                    break
                if command == "CAP":
                    sub = params[0].upper() if params else ""
                    if sub == "LS":
                        cap_wait = not registered
                        await send(":hub CAP * LS :")
                    elif sub == "REQ":
                        if not registered:
                            cap_wait = True
                        await send(f":hub CAP * NAK :{params[-1] if len(params) > 1 else ''}")
                    elif sub == "LIST":
                        await send(":hub CAP * LIST :")
                    elif sub == "END":
                        cap_wait = False
                elif command == "NICK" and not registered:
                    if params:
                        requested_nick = params[0]
                    else:
                        await send(f":hub 431 {requested_nick or '*'} :No nickname given")
                elif command == "USER":
                    if registered:
                        await send(f":hub 462 {self.nick} :You may not reregister")
                    elif len(params) < 4 or not params[0]:
                        await send(f":hub 461 {requested_nick or '*'} USER :Not enough parameters")
                    else:
                        user_seen = True
                elif registered and command == "PASS":
                    await send(f":hub 462 {self.nick} :You may not reregister")
                elif registered and command == "AUTHENTICATE":
                    await send(f":hub 904 {self.nick} :SASL authentication failed")
                elif command == "AUTHENTICATE":
                    await send(f":hub 904 {requested_nick or '*'} :SASL authentication failed")
                elif registered and command in ("SERVICE", "SQUIT"):
                    await send(f":hub 421 {self.nick} {command} :Unknown command")
                elif command == "PING":
                    token = params[-1] if params else ""
                    if token:
                        if self.registered:
                            try:
                                await self.send_upstream(f"PING :{token}")
                            except (OSError, ValueError):
                                await send(f":hub PONG hub :{token}")
                        else:
                            await send(f":hub PONG hub :{token}")
                elif command == "PONG":
                    pass
                elif command == "QUIT":
                    if params:
                        quit_reason = params[0]
                    break
                elif registered and command == "JOIN" and params \
                        and self.fold(params[0]) in self.joined:
                    await self.show_channel(writer, self.joined[self.fold(params[0])])
                elif registered:
                    if not self.registered:
                        if command != "NOTICE":
                            await send(f":hub 451 {self.nick} :You have not registered")
                        continue
                    try:
                        await self.send_command(line, exclude=writer)
                    except ConnectionError:
                        if command != "NOTICE":
                            await send(f":hub 451 {self.nick} :You have not registered")
                        continue
                    except (OSError, ValueError) as error:
                        SERVER.warning("IRC client command failed: %s", error)
                        if command != "NOTICE":
                            await send(f":hub NOTICE {self.nick} :IRC command failed")
                        continue
                if not registered and requested_nick and user_seen and not cap_wait:
                    await send(f":hub 001 {requested_nick} :Connected to IRC bot")
                    await send(f":hub 002 {requested_nick} :Your host is hub, running version UkagakaIRC/1")
                    await send(f":hub 003 {requested_nick} :This server was created {datetime.now().strftime('%Y-%m-%d')}")
                    await send(f":hub 004 {requested_nick} hub UkagakaIRC/1 iw bklmntv")
                    await send(self.isupport_line(requested_nick))
                    await send(f":hub 422 {requested_nick} :MOTD unavailable")
                    if requested_nick != self.nick:
                        await send(f":{requested_nick}!{self.args.username}@hub NICK :{self.nick}")
                    registered = True
                    for channel in tuple(self.joined.values()):
                        await self.show_channel(writer, channel)
                    self.clients.add(writer)
                    await self.refresh_away()
        except (OSError, ValueError, asyncio.LimitOverrunError) as error:
            SERVER.warning("IRC client disconnected: %s", error)
        finally:
            was_client = writer in self.clients
            self.clients.discard(writer)
            if was_client and requested_nick:
                await self.broadcast(
                    f":{requested_nick}!{self.args.username}@hub QUIT :{quit_reason or 'Client Quit'}")
            if was_client:
                await self.refresh_away()
            writer.close()
            try:
                await writer.wait_closed()
            except OSError as error:
                SERVER.warning("IRC client close failed: %s", error)

    async def run(self):
        server = await asyncio.start_server(self.client_session, self.args.client_host,
                                            self.args.client_port,
                                            limit=LINE_LIMIT + SERVER_TAG_EXTRA + 2)
        try:
            http = ThreadingHTTPServer((self.args.listen_host, self.args.listen_port), Handler)
            configure_server(http, "irc")
        except (OSError, ValueError):
            server.close()
            await server.wait_closed()
            raise
        http.bot = self
        self.http_server = http
        http.loop = asyncio.get_running_loop()
        self.chat_log = ChannelLog(http.file_root / "log")
        queue_stop, queue_thread = start_worker(
            http, {"command.txt": lambda body: process_queued_command(http, body)}, LOG
        )
        text_stop, text_thread = start_text_worker(
            http, lambda file, stop: process_text(http, file, stop), LOG
        )
        http_thread = threading.Thread(target=http.serve_forever)
        http_thread.start()
        LOG.info("IRC API listening on %s:%d", *http.server_address)
        log_web_ui(LOG, http)
        LOG.info("IRC client endpoint listening on %s", server.sockets[0].getsockname())
        sender = asyncio.create_task(self.event_sender()) if self.args.use_hub else None
        try:
            async with server:
                await self.run_upstream()
        finally:
            text_stop.set()
            queue_stop.set()
            await asyncio.to_thread(text_thread.join)
            await asyncio.to_thread(queue_thread.join)
            if sender is not None:
                sender.cancel()
                try:
                    await sender
                except asyncio.CancelledError:
                    pass
            await asyncio.to_thread(http.shutdown)
            http.server_close()
            http_thread.join()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replace", action="store_true", help="stop the existing instance from this repository")
    parser.add_argument("--config", help="TOML configuration file (default: .ukagaka in current directory, then ~/.ukagaka)")
    parser.add_argument("--server")
    parser.add_argument("--port", type=int)
    parser.add_argument("--tls", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--nick")
    parser.add_argument("--username")
    parser.add_argument("--realname")
    parser.add_argument("--channel", action="append")
    parser.add_argument("--auto", action="append", choices=AUTO_FEATURES, metavar="NAME",
                        help="enable an automatic BOT feature (repeatable): rejoin, join-invite, op or op-retake; "
                             "any --auto replaces the [irc] auto list, it does not add to it")
    parser.add_argument("--rejoin-delay", type=float,
                        help="seconds before the first automatic rejoin after a KICK (default: 10)")
    parser.add_argument("--rejoin-max-attempts", type=int,
                        help="maximum automatic rejoin JOINs per channel per connection (default: 5; 0 disables rejoining)")
    parser.add_argument("--invite-cooldown", type=float,
                        help="seconds to ignore repeat invites to a channel after an automatic join attempt (default: 60)")
    parser.add_argument("--password-env")
    parser.add_argument("--sasl-account")
    parser.add_argument("--sasl-password-env")
    parser.add_argument("--client-host")
    parser.add_argument("--client-port", type=int)
    parser.add_argument("--use-hub", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--hub-url")
    parser.add_argument("--hub-timeout", type=float)
    parser.add_argument("--command-timeout", type=float,
                        help="seconds to wait for one /v1/command or /v1/send request (default: 10)")
    parser.add_argument("--connect-timeout", type=float, help="IRC connection timeout in seconds")
    parser.add_argument("--away-timeout", type=float, help="seconds to wait for 305/306 before clearing a pending automatic AWAY")
    parser.add_argument("--interval", type=float, help="seconds between text file IRC messages (default: 2)")
    parser.add_argument("--listen-host")
    parser.add_argument("--listen-port", type=int)
    add_log_argument(parser)
    args = parser.parse_args(argv)
    defaults = {
        "server": "dh.ircnet.ne.jp", "port": 6697, "tls": True,
        "nick": None, "username": "Ukagaka_HUB", "realname": "Ukagaka HUB",
        "channel": ["#ukagaka-hub"], "auto": [],
        "rejoin_delay": 10, "rejoin_max_attempts": 5, "invite_cooldown": 60,
        "password_env": None,
        "sasl_account": None, "sasl_password_env": None,
        "client_host": "0.0.0.0", "client_port": 16667,
        "use_hub": True, "hub_url": "http://127.0.0.1:8090", "hub_timeout": 15,
        "command_timeout": 10,
        "connect_timeout": 15,
        "away_timeout": 30,
        "interval": 2.0,
        "listen_host": "0.0.0.0", "listen_port": 8091,
    }
    config, chosen, checked = load_resolved_config(parser, args.config)
    attach_config_info(args, chosen, checked, config)
    section = apply_section(
        parser, args, config, "irc", defaults,
        numeric={"hub_timeout", "command_timeout", "connect_timeout", "interval", "away_timeout",
                 "rejoin_delay", "rejoin_max_attempts", "invite_cooldown"},
        types={"nick": str, "username": str, "channel": list, "auto": list, "password_env": str, "sasl_account": str, "sasl_password_env": str},
    )
    if "channel" in section and not all(isinstance(item, str) for item in section["channel"]):
        parser.error("[irc].channel must contain only strings")
    if args.nick is None:
        args.nick = "".join(secrets.choice(string.ascii_lowercase) for _ in range(6))
    if not all(1 <= port <= 65535 for port in (args.port, args.client_port, args.listen_port)):
        parser.error("port must be between 1 and 65535")
    if not math.isfinite(args.hub_timeout) or args.hub_timeout <= 0:
        parser.error("hub-timeout must be positive and finite")
    if not math.isfinite(args.command_timeout) or args.command_timeout <= 0:
        parser.error("command-timeout must be positive and finite")
    if not math.isfinite(args.connect_timeout) or args.connect_timeout <= 0:
        parser.error("connect-timeout must be positive and finite")
    if not math.isfinite(args.away_timeout) or args.away_timeout <= 0:
        parser.error("away-timeout must be positive and finite")
    try:
        validate_http_url(args.hub_url)
    except ValueError as error:
        parser.error(f"hub-url {error}")
    if not math.isfinite(args.interval) or args.interval < 0:
        parser.error("interval must be a non-negative finite number")
    if any(item not in AUTO_FEATURES for item in args.auto):
        parser.error("auto features must be only: " + ", ".join(AUTO_FEATURES))
    args.auto = list(dict.fromkeys(args.auto))
    if not math.isfinite(args.rejoin_delay) or args.rejoin_delay < 0:
        parser.error("rejoin-delay must be a non-negative finite number")
    if not math.isfinite(args.invite_cooldown) or args.invite_cooldown < 0:
        parser.error("invite-cooldown must be a non-negative finite number")
    if not math.isfinite(args.rejoin_max_attempts) or args.rejoin_max_attempts < 0 \
            or int(args.rejoin_max_attempts) != args.rejoin_max_attempts:
        parser.error("rejoin-max-attempts must be a non-negative integer")
    args.rejoin_max_attempts = int(args.rejoin_max_attempts)
    for name in ("server", "nick", "username", "realname", "listen_host", "client_host"):
        value = getattr(args, name)
        if not value or any(c in value for c in "\r\n\x00"):
            parser.error(f"{name} must not be empty or contain control delimiters")
    for name in ("server", "nick", "username", "listen_host", "client_host"):
        if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in getattr(args, name)):
            parser.error(f"{name} must be a single token")
    if args.password_env is not None and not args.password_env.strip():
        parser.error("password-env must be a non-empty environment variable name")
    if args.sasl_password_env is not None and not args.sasl_password_env.strip():
        parser.error("sasl-password-env must be a non-empty environment variable name")
    if args.sasl_account is not None and (not args.sasl_account.strip() or any(c in args.sasl_account for c in "\r\n\x00")):
        parser.error("sasl-account must be a non-empty single line")
    for channel in args.channel:
        if not channel.startswith(("#", "&", "+", "!")) or any(
            c.isspace() or ord(c) < 32 or ord(c) == 127 for c in channel
        ):
            parser.error("channel must be a single IRC channel name")
    args.log_levels = resolve_log(parser, args, config)
    return args


def main():
    args = parse_args()
    install_sigterm_handler()
    with service_instance("irc", args.replace) as instance:
        run(args, instance)


def run(args, instance):
    setup_logging("irc", args.log_levels)
    LOG.info(
        "IRC settings: server=%s port=%d TLS=%s nick=%s username=%s channels=%s",
        args.server, args.port, args.tls, args.nick, args.username,
        ", ".join(args.channel) if args.channel else "(none)",
    )
    LOG.info("HUB forwarding %s", "enabled" if args.use_hub else "disabled")
    if getattr(args, "auto", None):
        LOG.info("Automatic BOT features enabled: %s", ", ".join(args.auto))
    log_config_info(LOG, args)
    async def run_irc():
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        instance.on_replace(lambda: loop.call_soon_threadsafe(task.cancel))
        try:
            await IRC(args).run()
        except asyncio.CancelledError:
            LOG.info("Stopping IRC")

    try:
        asyncio.run(run_irc())
    except KeyboardInterrupt:
        LOG.info("Stopping IRC")


if __name__ == "__main__":
    main()
