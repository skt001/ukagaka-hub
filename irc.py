#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Independent IRC connection and local inside-the-bot client endpoint."""

import argparse
import asyncio
import base64
import json
import logging
import math
import os
import secrets
import ssl
import string
import threading
from concurrent.futures import TimeoutError as FutureTimeoutError
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from common.instance import service_instance
from common.web_api import add_log_argument, apply_section, configure_server, enqueue, load_config, LOG_BACKUP_COUNT, LOG_MAX_BYTES, log_web_ui, PeerError, peer, report, resolve_log, setup_logging, start_text_worker, start_worker, validate_http_url, WebFiles

LOG = logging.getLogger("irc.system")
CLIENT = logging.getLogger("irc.client")
SERVER = logging.getLogger("irc.server")
LINE_LIMIT = 512
MAX_BODY = 65536
PING_INTERVAL = 60
PREFIX_MARKS = (("~", "q"), ("&", "a"), ("@", "o"), ("%", "h"), ("+", "v"))
PREFIX_LETTERS = frozenset(letter for _, letter in PREFIX_MARKS)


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


def irc_fold(value):
    return value.lower().translate(str.maketrans("[]\\^", "{}|~"))


def is_channel(name):
    return name.startswith(("#", "&", "+", "!"))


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
        return self.root / f"{name}.log"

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


def process_queued_command(server, body):
    if not isinstance(body, dict) or set(body) != {"line"} or not isinstance(body["line"], str):
        raise ValueError("expected an object containing only line")
    future = asyncio.run_coroutine_threadsafe(server.bot.send_command(body["line"]), server.loop)
    try:
        future.result(timeout=10)
    except FutureTimeoutError as error:
        future.cancel()
        raise RuntimeError("IRC command timed out; delivery unknown") from error


class Handler(WebFiles, BaseHTTPRequestHandler):
    server_version = "UkagakaIRC/1"
    service = "irc"

    def do_GET(self):
        if self.path == "/health":
            self.reply(200, {"service": "irc", "status": "running"})
        else:
            self.get_web_or_file()

    def do_POST(self):
        if self.path.startswith("/files/"):
            self.write_file("append")
            return
        if self.path != "/v1/command":
            self.reply(404, {"error": "not found"})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_BODY:
                raise ValueError("invalid Content-Length")
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict) or set(body) != {"line"} or not isinstance(body["line"], str):
                raise ValueError("expected an object containing only line")
            future = asyncio.run_coroutine_threadsafe(
                self.server.bot.send_command(body["line"]), self.server.loop
            )
            future.result(timeout=10)
        except (ValueError, UnicodeError) as error:
            self.reply(400, {"error": str(error)})
            return
        except FutureTimeoutError:
            future.cancel()
            self.reply(502, {"error": "IRC command timed out", "delivery": "unknown"})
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
        self.prefix_marks = list(PREFIX_MARKS)
        self.prefix_letters = set(PREFIX_LETTERS)
        self.mode_always_arg = set("beIk")
        self.mode_add_arg = {"l"}
        self.own_pending_joins = set()
        self.own_names = set()
        self.own_away_pending = False
        self.own_mode_pending = False
        self.write_lock = asyncio.Lock()
        self.clients = set()
        self.joined = {}
        self.topics = {}
        self.members = {}
        self.member_modes = {}
        self.events = asyncio.Queue(maxsize=256)
        self.chat_log = None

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
        want = not self.clients
        if want == self.away or self.own_away_pending:
            return
        self.own_away_pending = True
        try:
            await self.send_upstream("AWAY :No clients connected" if want else "AWAY")
        except (OSError, ValueError):
            self.own_away_pending = False

    async def send_command(self, line, exclude=None):
        prefix, command, params = parse_line(line)
        if prefix:
            raise ValueError("client prefixes are not allowed")
        if not self.registered:
            raise ConnectionError("IRC is not connected")
        own_mode_query = exclude is None and command == "MODE" and len(params) == 1 \
            and irc_fold(params[0]) == irc_fold(self.nick)
        await self.send_upstream(line)
        if own_mode_query:
            self.own_mode_pending = True
        if command == "PRIVMSG" and len(params) >= 2:
            if self.chat_log is not None and is_channel(params[0]) and irc_fold(params[0]) in self.joined:
                text = params[1]
                if text.startswith("\x01ACTION ") and text.endswith("\x01"):
                    self.chat_log.post(params[0], f"* {self.nick} {text[8:-1]}")
                elif not text.startswith("\x01"):
                    self.chat_log.post(params[0], f"<{self.nick}> {text}")
            await self.broadcast(
                f":{self.nick}!{self.args.username}@hub PRIVMSG {params[0]} :{params[1]}",
                exclude=exclude,
            )
            if not params[1].startswith("\x01"):
                target = params[0]
                self.enqueue_event(
                    self.nick, target, params[1],
                    not target.startswith(("#", "&", "+", "!")), own=True,
                )
        elif command == "NOTICE" and len(params) >= 2:
            if self.chat_log is not None and is_channel(params[0]) \
                    and irc_fold(params[0]) in self.joined and not params[1].startswith("\x01"):
                self.chat_log.post(params[0], f"-{self.nick}- {params[1]}")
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
                report(LOG, error, "Message not retried")
            finally:
                self.events.task_done()

    def update_state(self, prefix, command, params):
        speaker = prefix.split("!", 1)[0]
        if command == "001" and params:
            self.nick = params[0]
            self.registered = True
        elif command == "JOIN" and params:
            channel = params[0]
            key = irc_fold(channel)
            if irc_fold(speaker) == irc_fold(self.nick):
                self.joined[key] = channel
            self.members.setdefault(key, {})[irc_fold(speaker)] = speaker
            self.member_modes.setdefault(key, {}).setdefault(irc_fold(speaker), set())
        elif command == "PART" and params:
            key = irc_fold(params[0])
            self.members.get(key, {}).pop(irc_fold(speaker), None)
            self.member_modes.get(key, {}).pop(irc_fold(speaker), None)
            if irc_fold(speaker) == irc_fold(self.nick):
                self.joined.pop(key, None)
                self.members.pop(key, None)
                self.member_modes.pop(key, None)
                self.topics.pop(key, None)
        elif command == "KICK" and len(params) >= 2:
            key = irc_fold(params[0])
            self.members.get(key, {}).pop(irc_fold(params[1]), None)
            self.member_modes.get(key, {}).pop(irc_fold(params[1]), None)
            if irc_fold(params[1]) == irc_fold(self.nick):
                self.joined.pop(key, None)
                self.members.pop(key, None)
                self.member_modes.pop(key, None)
                self.topics.pop(key, None)
        elif command in ("QUIT", "NICK"):
            for key, members in self.members.items():
                old = members.pop(irc_fold(speaker), None)
                held = self.member_modes.get(key, {}).pop(irc_fold(speaker), None)
                if old and command == "NICK" and params:
                    mark = ""
                    if held:
                        mark = next((m for m, letter in self.prefix_marks if letter in held), "")
                    members[irc_fold(params[0])] = mark + params[0]
                    if held is not None:
                        self.member_modes.setdefault(key, {})[irc_fold(params[0])] = held
            if command == "NICK" and params and irc_fold(speaker) == irc_fold(self.nick):
                self.nick = params[0]
            if command == "QUIT" and irc_fold(speaker) == irc_fold(self.nick):
                self.joined.clear()
                self.members.clear()
                self.member_modes.clear()
                self.topics.clear()
        elif command == "MODE" and len(params) >= 2 and is_channel(params[0]):
            key = irc_fold(params[0])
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
                        folded = irc_fold(nick)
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
            key = irc_fold(params[2])
            members = self.members.setdefault(key, {})
            modes = self.member_modes.setdefault(key, {})
            marks = "".join(mark for mark, _ in self.prefix_marks)
            mark_to_letter = dict(self.prefix_marks)
            for name in params[3].split():
                bare = name.lstrip(marks)
                if not bare:
                    continue
                folded = irc_fold(bare)
                # A NAMES reply restates each member's prefixes, so replace
                # instead of unioning with possibly stale modes.
                held = {mark_to_letter[char]
                        for char in name[:len(name) - len(bare)]
                        if char in mark_to_letter}
                modes[folded] = held
                mark = next((m for m, letter in self.prefix_marks if letter in held), "")
                members[folded] = mark + bare
        elif command == "332" and len(params) >= 3:
            self.topics[irc_fold(params[1])] = params[2]
        elif command == "TOPIC" and len(params) >= 2:
            self.topics[irc_fold(params[0])] = params[1]
        elif command == "331" and len(params) >= 2:
            self.topics.pop(irc_fold(params[1]), None)
        elif command == "305":
            self.away = False
        elif command == "306":
            self.away = True
        elif command == "005" and params:
            for token in params[1:]:
                if token.startswith("CHANMODES="):
                    groups = token[len("CHANMODES="):].split(",")
                    if len(groups) == 4:
                        self.mode_always_arg = set(groups[0] + groups[1])
                        self.mode_add_arg = set(groups[2])
                elif token.startswith("PREFIX="):
                    value = token[len("PREFIX="):]
                    close = value.find(")")
                    if value.startswith("(") and close > 0:
                        letters = value[1:close]
                        mark_chars = value[close + 1:]
                        if mark_chars and len(mark_chars) == len(letters):
                            self.prefix_marks = list(zip(mark_chars, letters))
                            self.prefix_letters = set(letters)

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
            if irc_fold(nick) == irc_fold(self.nick):
                log.start(params[0])
            elif irc_fold(params[0]) in self.joined:
                log.post(params[0], f"* {nick} ({userhost}) has joined {params[0]}")
            return
        if command in ("QUIT", "NICK") and params is not None:
            for key, members in self.members.items():
                if irc_fold(nick) not in members:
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
        if not params or not is_channel(params[0]) or irc_fold(params[0]) not in self.joined:
            return
        channel, text = params[0], params[1] if len(params) >= 2 else ""
        if command == "PRIVMSG" and len(params) >= 2:
            if text.startswith("\x01ACTION ") and text.endswith("\x01"):
                log.post(channel, f"* {nick} {text[8:-1]}")
            elif not text.startswith("\x01"):
                log.post(channel, f"<{nick}> {text}")
        elif command == "NOTICE" and len(params) >= 2 and not text.startswith("\x01"):
            log.post(channel, f"-{nick}- {text}")
        elif command == "PART":
            if irc_fold(nick) == irc_fold(self.nick):
                log.close(channel)
            else:
                line = f"* {nick} ({userhost}) has left {channel}"
                if len(params) >= 2:
                    line += f" ({params[1]})"
                log.post(channel, line)
        elif command == "KICK" and len(params) >= 2:
            if irc_fold(params[1]) == irc_fold(self.nick):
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
            if not params:
                await self.send_upstream("PONG :")
            elif len(params) == 1:
                await self.send_upstream(f"PONG :{params[0]}")
            else:
                await self.send_upstream(f"PONG {' '.join(params[:-1])} :{params[-1]}")
            return
        if command == "001":
            LOG.info("IRC registered as %s", self.nick)
            channels = getattr(self.args, "channel", None) or []
            self.own_pending_joins = {irc_fold(channel) for channel in channels}
            for channel in channels:
                await self.send_upstream(f"JOIN {channel}")
            await self.refresh_away()
            return
        if command in ("432", "433") and not self.registered:
            self.nick += "_"
            CLIENT.warning("IRC nickname in use; trying %s", self.nick)
            await self.send_upstream(f"NICK {self.nick}")
            return
        if command == "PONG":
            return
        if command == "CAP":
            sub = params[1].upper() if len(params) >= 2 else ""
            caps = params[-1] if params else ""
            if sub == "LS":
                self.caps_offered = (self.caps_offered + " " + caps).strip()
                if not (len(params) >= 3 and params[2] == "*"):
                    offered = {token.split("=", 1)[0] for token in self.caps_offered.split()}
                    if "sasl" in offered and self.sasl_password() is not None:
                        await self.send_upstream("CAP REQ :sasl")
                    else:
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
            key = irc_fold(params[0])
            if irc_fold(sender) == irc_fold(self.nick) and key in self.own_pending_joins:
                self.own_pending_joins.discard(key)
                self.own_names.add(key)
        if command == "353" and len(params) >= 4 and irc_fold(params[2]) in self.own_names:
            return
        if command == "366" and len(params) >= 2 and irc_fold(params[1]) in self.own_names:
            self.own_names.discard(irc_fold(params[1]))
            return
        if command in ("403", "405", "471", "473", "474", "475") and len(params) >= 2 \
                and irc_fold(params[1]) in self.own_pending_joins:
            self.own_pending_joins.discard(irc_fold(params[1]))
            return
        if command in ("305", "306") and self.own_away_pending:
            self.own_away_pending = False
            await self.refresh_away()
            return
        if command == "221" and self.own_mode_pending:
            self.own_mode_pending = False
            return
        await self.broadcast(line)
        if command == "PRIVMSG" and len(params) >= 2:
            nick = prefix.split("!", 1)[0]
            target, text = params[0], params[1]
            if nick and not text.startswith("\x01") and irc_fold(nick) != irc_fold(self.nick):
                self.enqueue_event(nick, target, text, not target.startswith(("#", "&", "+", "!")))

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
                            server_hostname=self.args.server if context else None, limit=4096,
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
                delay = 1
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
                    if not raw:
                        raise ConnectionError("IRC connection closed")
                    ping_sent = False
                    if not raw.endswith(b"\n") or len(raw) > LINE_LIMIT:
                        raise ValueError("invalid or oversized IRC line")
                    await self.handle_upstream(raw.rstrip(b"\r\n").decode("utf-8", "replace"))
            except (PeerError, OSError, ValueError) as error:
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
                self.own_mode_pending = False
                self.joined.clear()
                self.members.clear()
                self.member_modes.clear()
                self.topics.clear()
                self.prefix_marks = list(PREFIX_MARKS)
                self.prefix_letters = set(PREFIX_LETTERS)
                self.mode_always_arg = set("beIk")
                self.mode_add_arg = {"l"}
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
        key = irc_fold(channel)
        writer.write(f":{self.nick}!{self.args.username}@hub JOIN :{channel}\r\n".encode())
        if key in self.topics:
            writer.write(f":hub 332 {self.nick} {channel} :{self.topics[key]}\r\n".encode())
        names = " ".join(self.members.get(key, {}).values()) or self.nick
        writer.write(f":hub 353 {self.nick} = {channel} :{names}\r\n".encode())
        writer.write(f":hub 366 {self.nick} {channel} :End of /NAMES list.\r\n".encode())
        await writer.drain()

    async def client_session(self, reader, writer):
        requested_nick = ""
        user_seen = False
        registered = False
        cap_wait = False

        async def send(line):
            writer.write((line + "\r\n").encode("utf-8"))
            await writer.drain()

        try:
            while True:
                raw = await reader.readline()
                if not raw:
                    break
                if not raw.endswith(b"\n") or len(raw) > LINE_LIMIT:
                    await send("ERROR :Invalid or oversized IRC line")
                    break
                line = raw.rstrip(b"\r\n").decode("utf-8", "replace")
                if not line:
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
                        await send(f":hub CAP * NAK :{params[-1] if len(params) > 1 else ''}")
                    elif sub == "LIST":
                        await send(":hub CAP * LIST :")
                    elif sub == "END":
                        cap_wait = False
                elif command == "NICK" and not registered:
                    requested_nick = params[0] if params else ""
                elif command == "USER":
                    if registered:
                        await send(f":hub 462 {self.nick} :You may not reregister")
                    else:
                        user_seen = True
                elif registered and command == "PASS":
                    await send(f":hub 462 {self.nick} :You may not reregister")
                elif registered and command == "AUTHENTICATE":
                    await send(f":hub 904 {self.nick} :SASL authentication failed")
                elif registered and command in ("SERVICE", "SQUIT"):
                    await send(f":hub 421 {self.nick} {command} :Unknown command")
                elif command == "PING":
                    await send(f":hub PONG hub :{params[0] if params else ''}")
                elif command == "PONG":
                    pass
                elif command == "QUIT":
                    break
                elif registered and command == "JOIN" and params and irc_fold(params[0]) in self.joined:
                    await self.show_channel(writer, self.joined[irc_fold(params[0])])
                elif registered:
                    if not self.registered:
                        await send(f":hub 451 {self.nick} :You have not registered")
                        continue
                    try:
                        await self.send_command(line, exclude=writer)
                    except ConnectionError:
                        await send(f":hub 451 {self.nick} :You have not registered")
                        continue
                    except (OSError, ValueError) as error:
                        SERVER.warning("IRC client command failed: %s", error)
                        await send(f":hub NOTICE {self.nick} :IRC command failed")
                        continue
                if not registered and requested_nick and user_seen and not cap_wait:
                    await send(f":hub 001 {requested_nick} :Connected to IRC bot")
                    await send(f":hub 422 {requested_nick} :MOTD unavailable")
                    if requested_nick != self.nick:
                        await send(f":{requested_nick}!{self.args.username}@hub NICK :{self.nick}")
                    registered = True
                    for channel in tuple(self.joined.values()):
                        await self.show_channel(writer, channel)
                    self.clients.add(writer)
                    await self.refresh_away()
        except (OSError, ValueError) as error:
            SERVER.warning("IRC client disconnected: %s", error)
        finally:
            was_client = writer in self.clients
            self.clients.discard(writer)
            if was_client:
                await self.refresh_away()
            writer.close()
            try:
                await writer.wait_closed()
            except OSError as error:
                SERVER.warning("IRC client close failed: %s", error)

    async def run(self):
        server = await asyncio.start_server(self.client_session, self.args.client_host,
                                            self.args.client_port, limit=4096)
        try:
            http = ThreadingHTTPServer((self.args.listen_host, self.args.listen_port), Handler)
            configure_server(http, "irc")
        except (OSError, ValueError):
            server.close()
            await server.wait_closed()
            raise
        http.bot = self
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
    parser.add_argument("--config", help="TOML configuration file (default: .ukagaka in current directory)")
    parser.add_argument("--server")
    parser.add_argument("--port", type=int)
    parser.add_argument("--tls", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--nick")
    parser.add_argument("--username")
    parser.add_argument("--realname")
    parser.add_argument("--channel", action="append")
    parser.add_argument("--password-env")
    parser.add_argument("--sasl-account")
    parser.add_argument("--sasl-password-env")
    parser.add_argument("--client-host")
    parser.add_argument("--client-port", type=int)
    parser.add_argument("--use-hub", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--hub-url")
    parser.add_argument("--hub-timeout", type=float)
    parser.add_argument("--connect-timeout", type=float, help="IRC connection timeout in seconds")
    parser.add_argument("--interval", type=float, help="seconds between text file IRC messages (default: 2)")
    parser.add_argument("--listen-host")
    parser.add_argument("--listen-port", type=int)
    add_log_argument(parser)
    args = parser.parse_args(argv)
    defaults = {
        "server": "dh.ircnet.ne.jp", "port": 6697, "tls": True,
        "nick": None, "username": "Ukagaka_HUB", "realname": "Ukagaka HUB",
        "channel": ["#ukagaka-hub"], "password_env": None,
        "sasl_account": None, "sasl_password_env": None,
        "client_host": "0.0.0.0", "client_port": 16667,
        "use_hub": True, "hub_url": "http://127.0.0.1:8090", "hub_timeout": 15,
        "connect_timeout": 15,
        "interval": 2.0,
        "listen_host": "0.0.0.0", "listen_port": 8091,
    }
    path = Path(args.config if args.config is not None else ".ukagaka")
    config = load_config(parser, path, args.config is not None)
    section = apply_section(
        parser, args, config, "irc", defaults,
        numeric={"hub_timeout", "connect_timeout", "interval"},
        types={"nick": str, "username": str, "channel": list, "password_env": str, "sasl_account": str, "sasl_password_env": str},
    )
    if "channel" in section and not all(isinstance(item, str) for item in section["channel"]):
        parser.error("[irc].channel must contain only strings")
    if args.nick is None:
        args.nick = "".join(secrets.choice(string.ascii_lowercase) for _ in range(6))
    if not all(1 <= port <= 65535 for port in (args.port, args.client_port, args.listen_port)):
        parser.error("port must be between 1 and 65535")
    if not math.isfinite(args.hub_timeout) or args.hub_timeout <= 0:
        parser.error("hub-timeout must be positive and finite")
    if not math.isfinite(args.connect_timeout) or args.connect_timeout <= 0:
        parser.error("connect-timeout must be positive and finite")
    try:
        validate_http_url(args.hub_url)
    except ValueError as error:
        parser.error(f"hub-url {error}")
    if not math.isfinite(args.interval) or args.interval < 0:
        parser.error("interval must be a non-negative finite number")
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
