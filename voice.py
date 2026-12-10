#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Independent VOICE service."""

import argparse
import http.client
import json
import logging
import math
import os
import platform
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from common.instance import service_instance
from common.web_api import WebFiles, add_log_argument, apply_section, attach_config_info, configure_server, enqueue, install_sigterm_handler, load_resolved_config, log_config_info, log_web_ui, report, resolve_log, setup_logging, start_text_worker, start_worker, validate_http_url

# Configured peers are contacted directly; environment proxies
# (http_proxy and friends) must not intercept them.
urlopen = build_opener(ProxyHandler({})).open

LOG = logging.getLogger("voice.system")
SERVER = logging.getLogger("voice.server")
CLIENT = logging.getLogger("voice.client")
MAX_BODY = 65536
ENGINE_TIMEOUT = 120
MAX_ENGINE_RESPONSE = 32 * 1024 * 1024
PLAYER_TIMEOUT = 600
JOIN_TIMEOUT = 10
_invalid_txt_warned = {}


class Uuid7:
    def __init__(self):
        self.last_ms = 0
        self.seq = 0

    def next(self):
        ms = time.time_ns() // 1_000_000
        if ms == self.last_ms:
            self.seq += 1
        else:
            self.last_ms = ms
            self.seq = 0
        value = ((ms & 0xFFFFFFFFFFFF) << 80
                 | 0x7 << 76
                 | (self.seq & 0xFFF) << 64
                 | 0x2 << 62
                 | secrets.randbits(62))
        h = f"{value:032x}"
        return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def split_sentences(text):
    parts = []
    remaining = text.strip()
    while remaining:
        if len(remaining) <= 60:
            parts.append(remaining)
            break
        limit = min(len(remaining), 100)
        urls = [(match.start(), match.end())
                for match in re.finditer(r"https?://\S+", remaining)]
        sentences, pauses = [], []
        for index, character in enumerate(remaining[:limit], 1):
            if any(start < index < end for start, end in urls):
                continue
            if character in "。！？!?\n" or (
                character == "." and (index == len(remaining) or remaining[index].isspace())
            ):
                sentences.append(index)
            elif character in "、，, \t":
                pauses.append(index)
        candidates = [position for position in sentences if position >= 30]
        if not candidates:
            candidates = [position for position in pauses if position >= 30]
        if candidates:
            end = min(candidates, key=lambda position: (abs(position - 60), -position))
        elif len(remaining) <= 100:
            end = len(remaining)
        else:
            end = limit
            for start, stop in urls:
                if start < end < stop and start:
                    end = start
                    break
        part = remaining[:end].strip()
        if part:
            parts.append(part)
        remaining = remaining[end:].strip()
    return parts


def selected_player(player):
    if player == "auto":
        return "winsound" if platform.system() == "Windows" else "aplay"
    return player


def play_one(player, path, timeout=None):
    resolved = selected_player(player)
    if player == "auto" and resolved == "winsound":
        import winsound
        winsound.PlaySound(str(path), winsound.SND_FILENAME)
        return 0
    return subprocess.run([resolved, str(path)],
                          timeout=PLAYER_TIMEOUT if timeout is None else timeout).returncode


def player_found(player):
    resolved = selected_player(player)
    if player == "auto" and resolved == "winsound":
        return True
    if os.sep in resolved or (os.altsep and os.altsep in resolved):
        return Path(resolved).is_file()
    return shutil.which(resolved) is not None


def check_speakers(engine, style_ids, timeout=5):
    """Return (configured IDs missing on the ENGINE, error text or None)."""
    try:
        with urlopen(f"{engine}/speakers", timeout=timeout) as response:
            speakers = json.load(response)
        found = {style["id"] for speaker in speakers
                 for style in speaker["styles"] if type(style["id"]) is int}
    except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException) as error:
        return None, str(error)
    return [style for style in style_ids if style not in found], None


def free_dest(out_dir, name):
    dest = out_dir / name
    while dest.exists():
        name = "_" + name
        dest = out_dir / name
    return dest


def parse_text_name(name):
    if name.startswith(".") or not name.endswith(".txt"):
        return None
    uuid, sep, model = name[:-4].rpartition("_")
    if not sep or not uuid or not model.isdigit():
        return None
    return uuid, int(model)


def synthesize(engine, style_id, text, timeout=ENGINE_TIMEOUT,
               max_bytes=MAX_ENGINE_RESPONSE):
    query = urlencode({"text": text, "speaker": style_id})
    request = Request(f"{engine}/audio_query?{query}", method="POST")
    with urlopen(request, timeout=timeout) as response:
        body = response.read(max_bytes + 1)
    if len(body) > max_bytes:
        raise ValueError(f"ENGINE audio_query response exceeds {max_bytes} bytes")
    request = Request(f"{engine}/synthesis?speaker={style_id}", data=body,
                      headers={"Content-Type": "application/json"}, method="POST")
    with urlopen(request, timeout=timeout) as response:
        audio = response.read(max_bytes + 1)
    if len(audio) > max_bytes:
        raise ValueError(f"ENGINE synthesis response exceeds {max_bytes} bytes")
    return audio


def segment_name(name):
    match = re.fullmatch(r"(.+_\d+)_([0-9]{6})\.wav", name)
    if not match or int(match.group(2)) == 0:
        return None
    return match.group(1), int(match.group(2))


def manifest_path(directory, stem):
    return directory / f".{stem}.segments.json"


def segment_paths(directory, stem, count):
    return [directory / f"{stem}_{index:06d}.wav" for index in range(1, count + 1)]


def read_segment_count(path):
    count = json.loads(path.read_text(encoding="utf-8"))["segments"]
    if type(count) is not int or not 1 <= count <= 999999:
        raise ValueError(f"invalid segment count in {path}")
    return count


def link_once(source, destination):
    try:
        os.link(source, destination)
    except FileExistsError:
        if not os.path.samefile(source, destination):
            raise FileExistsError(f"destination already exists: {destination}")


def remove_work(directory, allowed):
    entries = list(directory.iterdir())
    if any(entry.name not in allowed or entry.is_symlink() or not entry.is_file()
           for entry in entries):
        raise OSError(f"unexpected file in work directory: {directory}")
    for entry in sorted(entries, key=lambda path: path.name in ("published", "commit.json")):
        entry.unlink()
    directory.rmdir()


def write_work_json(directory, name, data):
    temporary = directory / f"{name[:-5]}.tmp"
    temporary.write_text(json.dumps(data), encoding="utf-8")
    temporary.replace(directory / name)


def publish_job(stage, txt, wav, mp3, done):
    job = json.loads((stage / "job.json").read_text(encoding="utf-8"))
    name = job["text"]
    if not isinstance(name, str) or Path(name).name != name or not parse_text_name(name):
        raise ValueError(f"invalid text name in {stage}")
    if job["destination"] not in ("mp3", "done"):
        raise ValueError(f"invalid destination in {stage}")
    target = mp3 if job["destination"] == "mp3" else done
    stem = Path(name).stem
    ready = stage / "ready.json"
    count = read_segment_count(ready)
    staged = segment_paths(stage, stem, count)
    if not all(path.is_file() and not path.is_symlink() for path in staged):
        raise ValueError(f"incomplete staged audio: {stage}")
    link_once(ready, manifest_path(target, stem))
    source, destination = txt / name, target / name
    if source.exists():
        link_once(source, destination)
        source.unlink()
    elif not destination.is_file():
        raise FileNotFoundError(f"text missing for staged job: {name}")
    for path in staged:
        link_once(path, wav / path.name)
    (stage / "published").touch()
    remove_work(stage, {"job.json", "ready.json", "published", *(path.name for path in staged)})
    LOG.info("Queued %d speech segments for %s", count, name)


def recover_jobs(txt, wav, mp3, done):
    for stage in sorted(wav.glob(".job-*")):
        if not stage.is_dir() or stage.is_symlink():
            raise OSError(f"invalid speech work directory: {stage}")
        if (stage / "published").is_file():
            allowed = {"job.json", "ready.json", "published"}
            allowed.update(path.name for path in stage.iterdir() if segment_name(path.name))
            remove_work(stage, allowed)
            continue
        job_file = stage / "job.json"
        if not job_file.exists() and all(path.name == "job.tmp" for path in stage.iterdir()):
            remove_work(stage, {"job.tmp"})
            continue
        job = json.loads(job_file.read_text(encoding="utf-8"))
        name = job["text"]
        if not isinstance(name, str) or Path(name).name != name or not parse_text_name(name):
            raise ValueError(f"invalid text name in {stage}")
        if (stage / "ready.json").is_file():
            publish_job(stage, txt, wav, mp3, done)
        else:
            if not (txt / name).is_file():
                raise OSError(f"text missing for incomplete staged job: {name}")
            stem = Path(name).stem
            allowed = {"job.json", "ready.tmp"}
            allowed.update(path.name for path in stage.iterdir()
                           if (segment := segment_name(path.name)) and segment[0] == stem)
            remove_work(stage, allowed)
            LOG.warning("Discarded incomplete synthesis work for %s; text will be retried", name)


def convert(engine, txt, wav, mp3, done, ffmpeg, engine_timeout=ENGINE_TIMEOUT):
    for path in sorted(txt.iterdir()):
        if not path.is_file() or path.name.startswith(".") \
                or not path.name.endswith(".txt") or parse_text_name(path.name):
            continue
        try:
            metadata = path.stat()
            signature = (metadata.st_size, metadata.st_mtime_ns)
        except OSError:
            signature = None
        if _invalid_txt_warned.get(path.name) != signature:
            _invalid_txt_warned[path.name] = signature
            LOG.warning("Ignoring text queue file with a non-conforming name: %s "
                        "(expected <ID>_<speaker ID>.txt)", path.name)
    texts = sorted(path for path in txt.iterdir()
                   if path.is_file() and parse_text_name(path.name))
    for path in texts:
        _, model_id = parse_text_name(path.name)
        SERVER.info("Reading text queue file %s", path.name)
        if any((directory / path.name).exists() or manifest_path(directory, path.stem).exists()
               for directory in (mp3, done)) or (mp3 / f"{path.stem}.mp3").exists():
            CLIENT.error("Text queue destination already exists for %s; left in %s", path.name, txt)
            return False
        sentences = split_sentences(path.read_text(encoding="utf-8"))
        if not sentences or len(sentences) > 999999:
            CLIENT.error("Invalid number of speech segments for %s; left in %s", path.name, txt)
            return False
        staged_names = [f"{path.stem}_{index:06d}.wav" for index in range(1, len(sentences) + 1)]
        if any((directory / name).exists() for name in staged_names for directory in (wav, mp3, done)):
            CLIENT.error("Voice queue destination already exists for %s; left in %s", path.name, txt)
            return False
        stage = Path(tempfile.mkdtemp(prefix=".job-", dir=wav))
        write_work_json(stage, "job.json",
                        {"text": path.name, "destination": "mp3" if ffmpeg else "done"})
        for name, sentence in zip(staged_names, sentences):
            try:
                audio = synthesize(engine, model_id, sentence, timeout=engine_timeout)
            except (OSError, ValueError, RuntimeError, http.client.HTTPException) as error:
                target = urlsplit(engine).netloc.rsplit("@", 1)[-1]
                CLIENT.warning("VOICEVOX %s synthesis failed for %s (style %s): %s; left in %s",
                               target, path.name, model_id, error, txt)
                remove_work(stage, {"job.json", *staged_names})
                return False
            (stage / name).write_bytes(audio)
        write_work_json(stage, "ready.json", {"segments": len(sentences)})
        publish_job(stage, txt, wav, mp3, done)
    return True


def file_identity(path):
    metadata = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"not a regular file: {path}")
    return [metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns]


def finish_archive(stage, mp3):
    commit = json.loads((stage / "commit.json").read_text(encoding="utf-8"))
    stem, identities = commit["stem"], commit["identities"]
    if not isinstance(stem, str) or Path(stem).name != stem or not parse_text_name(f"{stem}.txt"):
        raise ValueError(f"invalid archive name in {stage}")
    if not isinstance(identities, list) or not 1 <= len(identities) <= 999999:
        raise ValueError(f"invalid archive metadata in {stage}")
    paths = segment_paths(mp3, stem, len(identities))
    encoded, destination = stage / "archive.mp3", mp3 / f"{stem}.mp3"
    if not encoded.is_file():
        if destination.is_file() and not manifest_path(mp3, stem).exists() and not any(
            path.exists() for path in paths
        ):
            remove_work(stage, {"job.json", "combined.wav", "archive.mp3", "commit.json"})
            return
        raise OSError(f"encoded audio missing in {stage}")
    if not destination.exists() and not all(path.exists() for path in paths):
        raise OSError(f"played segments missing before publishing {stem}")
    for path, identity in zip(paths, identities):
        if path.exists() and file_identity(path) != identity:
            raise ValueError(f"played segment changed during encoding: {path.name}")
    link_once(encoded, destination)
    for path, identity in zip(paths, identities):
        if path.exists():
            if file_identity(path) != identity:
                raise ValueError(f"played segment changed before deletion: {path.name}")
            path.unlink()
    manifest_path(mp3, stem).unlink(missing_ok=True)
    remove_work(stage, {"job.json", "combined.wav", "archive.mp3", "commit.json"})
    LOG.info("Archived played audio as %s", destination.name)


def recover_archives(mp3):
    for stage in sorted(mp3.glob(".archive-*")):
        if not stage.is_dir() or stage.is_symlink():
            raise OSError(f"invalid archive work directory: {stage}")
        if (stage / "commit.json").is_file():
            finish_archive(stage, mp3)
        else:
            job_file = stage / "job.json"
            if not job_file.exists() and all(path.name == "job.tmp" for path in stage.iterdir()):
                remove_work(stage, {"job.tmp"})
                continue
            job = json.loads(job_file.read_text(encoding="utf-8"))
            stem = job["stem"]
            if not isinstance(stem, str) or Path(stem).name != stem or not parse_text_name(f"{stem}.txt"):
                raise ValueError(f"invalid archive name in {stage}")
            if (mp3 / f"{stem}.mp3").exists():
                raise OSError(f"MP3 exists for incomplete archive: {stem}")
            remove_work(stage, {"job.json", "combined.wav", "archive.mp3", "commit.tmp"})
            LOG.warning("Discarded incomplete MP3 encoding for %s; WAV files retained", stem)


def archive_voice(stem, wav, mp3, ffmpeg):
    manifest = manifest_path(mp3, stem)
    if not manifest.is_file():
        return
    if not (mp3 / f"{stem}.txt").is_file():
        CLIENT.warning("Text file missing for %s; played WAV files retained", stem)
        return
    try:
        count = read_segment_count(manifest)
        if any(path.exists() for path in segment_paths(wav, stem, count)):
            return
        paths = segment_paths(mp3, stem, count)
        if not all(path.is_file() for path in paths):
            raise ValueError("played segments are incomplete")
        before = [file_identity(path) for path in paths]
        if not ffmpeg:
            CLIENT.warning("FFmpeg unavailable; played WAV files for %s retained in %s", stem, mp3)
            return
        if (mp3 / f"{stem}.mp3").exists():
            raise FileExistsError(f"MP3 destination already exists for {stem}")
        stage = Path(tempfile.mkdtemp(prefix=".archive-", dir=mp3))
        write_work_json(stage, "job.json", {"stem": stem})
        try:
            combined = stage / "combined.wav"
            with wave.open(str(combined), "wb") as output:
                expected = None
                for path in paths:
                    with wave.open(str(path), "rb") as source:
                        params = (source.getnchannels(), source.getsampwidth(),
                                  source.getframerate(), source.getcomptype())
                        if expected is None:
                            expected = params
                            output.setnchannels(params[0])
                            output.setsampwidth(params[1])
                            output.setframerate(params[2])
                            output.setcomptype(params[3], source.getcompname())
                        elif params != expected:
                            raise ValueError("incompatible WAV formats")
                        frames_read = 0
                        frame_size = params[0] * params[1]
                        while frames := source.readframes(65536):
                            if len(frames) % frame_size:
                                raise ValueError(f"invalid WAV frames: {path.name}")
                            frames_read += len(frames) // frame_size
                            output.writeframes(frames)
                        if frames_read != source.getnframes():
                            raise ValueError(f"truncated WAV: {path.name}")
            encoded = stage / "archive.mp3"
            result = subprocess.run(
                [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-n",
                 "-i", str(combined), "-c:a", "libmp3lame", "-b:a", "32k", str(encoded)],
                capture_output=True, text=True, timeout=ENGINE_TIMEOUT,
            )
            if result.returncode:
                raise RuntimeError(f"FFmpeg exited {result.returncode}: {result.stderr.strip()}")
            if any(file_identity(path) != identity for path, identity in zip(paths, before)):
                raise ValueError("played segment changed during encoding")
            write_work_json(stage, "commit.json", {"stem": stem, "identities": before})
            finish_archive(stage, mp3)
        except (OSError, ValueError, KeyError, TypeError, EOFError, wave.Error,
                RuntimeError, subprocess.SubprocessError):
            if stage.exists() and not (stage / "commit.json").exists():
                remove_work(stage, {"job.json", "combined.wav", "archive.mp3", "commit.tmp"})
            raise
    except (OSError, ValueError, KeyError, TypeError, EOFError, wave.Error,
            RuntimeError, subprocess.SubprocessError) as error:
        CLIENT.warning("Could not archive %s: %s; played WAV files retained where possible", stem, error)


def finish_done(stem, wav, done, discard=False):
    manifest = manifest_path(done, stem)
    if not (done / f"{stem}.txt").is_file():
        CLIENT.warning("Text file missing for %s; played WAV files retained", stem)
        return
    count = read_segment_count(manifest)
    if any(path.exists() for path in segment_paths(wav, stem, count)):
        return
    if all(path.is_file() for path in segment_paths(done, stem, count)):
        manifest.unlink()
        if discard:
            for path in segment_paths(done, stem, count):
                path.unlink()
    else:
        CLIENT.warning("Played segments are incomplete for %s", stem)


def play(wav, mp3, done, player, ffmpeg, discard=False):
    player_name = selected_player(player)
    wavs = sorted(path for path in wav.iterdir()
                  if path.is_file() and not path.name.startswith(".") and path.suffix == ".wav")
    for path in wavs:
        segment = segment_name(path.name)
        stem = segment[0] if segment else None
        targets = [directory for directory in (mp3, done)
                   if stem and manifest_path(directory, stem).is_file()]
        if len(targets) > 1:
            CLIENT.error("Conflicting speech manifests for %s", path.name)
            return False
        target = targets[0] if targets else done
        destination = target / path.name if targets else free_dest(target, path.name)
        if targets and destination.exists():
            if not os.path.samefile(path, destination):
                CLIENT.error("Played audio destination already exists: %s", destination)
                return False
            path.unlink()
        else:
            SERVER.info("Reading voice queue file %s", path.name)
            try:
                code = play_one(player, path)
            except subprocess.TimeoutExpired:
                CLIENT.error("Playback timed out (%s): %s; left in %s",
                             player_name, path.name, wav)
                return False
            except FileNotFoundError:
                CLIENT.error("Player not found: %s", player_name)
                return False
            except OSError as error:
                CLIENT.error("Cannot start player %s: %s", player_name, error)
                return False
            except (RuntimeError, ValueError) as error:
                CLIENT.error("Playback failed (%s): %s", player_name, error)
                return False
            if code != 0:
                CLIENT.error("Playback failed (%s): %s; left in %s", code, path.name, wav)
                return False
            link_once(path, destination)
            path.unlink()
            LOG.info("Played %s -> %s", path.name, destination)
        if targets and target == mp3:
            archive_voice(stem, wav, mp3, ffmpeg)
        elif targets:
            finish_done(stem, wav, done, discard)
    return True


class Handler(WebFiles, BaseHTTPRequestHandler):
    server_version = "UkagakaVoice/1"
    service = "voice"

    def do_GET(self):
        if self.path == "/health":
            alive = self.server.speech_thread.is_alive()

            def count(directory, predicate):
                try:
                    return sum(1 for path in directory.iterdir()
                               if path.is_file() and predicate(path.name))
                except OSError:
                    return 0

            txt_pending = count(self.server.txt, parse_text_name)
            txt_invalid = count(self.server.txt, lambda name: name.endswith(".txt")
                                and not name.startswith(".")
                                and parse_text_name(name) is None)
            wav_pending = count(self.server.wav, lambda name: name.endswith(".wav")
                                and not name.startswith("."))
            self.reply(200 if alive else 503, {
                "service": "voice",
                "status": "running" if alive else "worker stopped",
                "worker": "running" if alive else "stopped",
                "engine": getattr(self.server, "engine", None),
                "player": getattr(self.server, "player", None),
                "txt_pending": txt_pending,
                "txt_invalid": txt_invalid,
                "wav_pending": wav_pending,
            }, cors=True)
        else:
            self.get_web_or_file()

    def do_POST(self):
        if not self.check_write_allowed():
            return
        if self.path.startswith("/files/"):
            self.write_file("append")
            return
        if self.path != "/v1/send":
            self.reply(404, {"error": "not found"})
            return
        if self.path == "/v1/send" and not self.server.speech_thread.is_alive():
            self.reply(503, {"error": "speech worker stopped"})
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
            report(LOG, error, "Could not enqueue VOICE request")
            self.reply(500, {"error": "could not write queue"})
            return
        self.reply(202, {"status": "queued"})


def validate_body(body):
    if not isinstance(body, dict) or set(body) != {"text", "scope"}:
        raise ValueError("expected an object containing text and scope")
    if not isinstance(body["text"], str) or not body["text"].strip():
        raise ValueError("text must be a non-empty string")
    # 0 and 1 keep their historical main/sub alias meaning; any larger
    # value is a VOICEVOX style ID used directly.
    if type(body["scope"]) is not int or body["scope"] < 0:
        raise ValueError("scope must be a non-negative integer style ID (0=main, 1=sub)")


def process_send(server, body):
    validate_body(body)
    if not server.speech_thread.is_alive():
        raise RuntimeError("speech worker stopped; text not queued")
    style = (server.main_style if body["scope"] == 0
             else server.sub_style if body["scope"] == 1
             else body["scope"])
    name = f"{server.names.next()}_{style}.txt"
    temporary = server.txt / f".tmp-{name}"
    temporary.write_text(body["text"], encoding="utf-8")
    temporary.replace(server.txt / name)
    LOG.info("Queued text file %s", name)


def process_text(server, file, stop):
    body = {"text": file.read(), "scope": 0}
    validate_body(body)
    enqueue(server, "send.txt", body)
    return True


def start_queues(server):
    return start_worker(server, {"send.txt": lambda body: process_send(server, body)}, LOG)


def ffmpeg_encoder():
    executable = shutil.which("ffmpeg")
    if not executable:
        CLIENT.warning("FFmpeg not found; played text and WAV files will be kept in done")
        return None
    try:
        result = subprocess.run([executable, "-hide_banner", "-encoders"],
                                capture_output=True, text=True, timeout=ENGINE_TIMEOUT)
    except (OSError, UnicodeError, subprocess.SubprocessError) as error:
        CLIENT.warning("Cannot inspect FFmpeg encoders: %s; played files will be kept in done", error)
        return None
    if result.returncode:
        CLIENT.warning("FFmpeg encoder probe failed (%s): %s; played files will be kept in done",
                       result.returncode, result.stderr.strip())
        return None
    if not re.search(r"^\s*A\S{5}\s+libmp3lame(?:\s|$)", result.stdout, re.MULTILINE):
        CLIENT.warning("FFmpeg libmp3lame encoder unavailable; played files will be kept in done")
        return None
    return executable


def speech_loop(server, stop):
    global PLAYER_TIMEOUT
    PLAYER_TIMEOUT = getattr(server, "player_timeout", PLAYER_TIMEOUT)
    try:
        ffmpeg = ffmpeg_encoder() if server.convert_to_mp3 else None
        discard = not server.keep_voice_file and not server.convert_to_mp3
        recover_jobs(server.txt, server.wav, server.mp3, server.done)
        recover_archives(server.mp3)
        for manifest in sorted(server.done.glob(".*.segments.json")):
            finish_done(manifest.name[1:-len(".segments.json")], server.wav, server.done, discard)
        for manifest in sorted(server.mp3.glob(".*.segments.json")):
            archive_voice(manifest.name[1:-len(".segments.json")], server.wav, server.mp3, ffmpeg)
        while not stop.is_set():
            if not convert(server.engine, server.txt, server.wav, server.mp3, server.done, ffmpeg,
                           engine_timeout=getattr(server, "engine_timeout", ENGINE_TIMEOUT)):
                LOG.error("Speech worker stopped after conversion failure")
                return
            if not play(server.wav, server.mp3, server.done, server.player, ffmpeg, discard):
                LOG.error("Speech worker stopped after playback failure")
                return
            stop.wait(server.interval)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        LOG.exception("Speech worker stopped: %s", error)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replace", action="store_true", help="stop the existing instance from this repository")
    parser.add_argument("--config", help="TOML configuration file (default: .ukagaka in current directory, then ~/.ukagaka)")
    parser.add_argument("--listen-host")
    parser.add_argument("--listen-port", type=int)
    parser.add_argument("--engine")
    parser.add_argument("--player")
    parser.add_argument("--main", type=int)
    parser.add_argument("--sub", type=int)
    parser.add_argument("--interval", type=float)
    parser.add_argument("--player-timeout", type=float, help="playback timeout in seconds")
    parser.add_argument("--engine-timeout", type=float, help="ENGINE request timeout in seconds")
    parser.add_argument("--keep-voice-file", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--convert-to-mp3", action=argparse.BooleanOptionalAction, default=None)
    add_log_argument(parser)
    args = parser.parse_args(argv)
    defaults = {"listen_host": "0.0.0.0", "listen_port": 8093,
                "engine": "http://127.0.0.1:50021", "player": "auto",
                "main": 108, "sub": 3, "interval": 1.0,
                "player_timeout": 600, "engine_timeout": 120,
                "keep_voice_file": False, "convert_to_mp3": False}
    config, chosen, checked = load_resolved_config(parser, args.config)
    attach_config_info(args, chosen, checked, config)
    apply_section(parser, args, config, "voice", defaults,
                  numeric={"interval", "player_timeout", "engine_timeout"})
    try:
        validate_http_url(args.engine)
    except ValueError as error:
        parser.error(f"engine {error}")
    if not args.listen_host.strip() or not args.player.strip():
        parser.error("listen host and player must be non-empty")
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in args.listen_host):
        parser.error("listen host must be a single host without whitespace")
    if any(ord(c) < 32 or ord(c) == 127 for c in args.player):
        parser.error("player must not contain control characters")
    if not 1 <= args.listen_port <= 65535 or min(args.main, args.sub) < 0:
        parser.error("invalid listen port or style ID")
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("interval must be positive and finite")
    if not math.isfinite(args.player_timeout) or args.player_timeout <= 0 \
            or not math.isfinite(args.engine_timeout) or args.engine_timeout <= 0:
        parser.error("player_timeout and engine_timeout must be positive and finite")
    args.log_levels = resolve_log(parser, args, config)
    return args


def main():
    args = parse_args()
    install_sigterm_handler()
    with service_instance("voice", args.replace) as instance:
        run(args, instance)


def run(args, instance):
    setup_logging("voice", args.log_levels)
    log_config_info(LOG, args)
    if not player_found(args.player):
        CLIENT.warning("Player executable not found: %s "
                       "(player takes a single executable name or path, "
                       "without arguments; playback will fail until fixed)", args.player)
    missing, probe_error = check_speakers(
        args.engine.rstrip("/"), [args.main, args.sub],
        timeout=min(getattr(args, "engine_timeout", 120), 5))
    if probe_error is not None:
        CLIENT.warning("Could not check speaker IDs on ENGINE %s: %s; continuing",
                       args.engine, probe_error)
    elif missing:
        CLIENT.warning("Configured speaker IDs not found on ENGINE %s: %s; "
                       "synthesis with those styles will fail",
                       args.engine, ", ".join(str(style) for style in missing))
    server = ThreadingHTTPServer((args.listen_host, args.listen_port), Handler)
    configure_server(server, "voice")
    for name in ("txt", "wav", "mp3", "done"):
        path = server.file_root / name
        path.mkdir(parents=True, exist_ok=True)
        setattr(server, name, path)
    server.engine = args.engine.rstrip("/")
    server.player_timeout = getattr(args, "player_timeout", PLAYER_TIMEOUT)
    server.engine_timeout = getattr(args, "engine_timeout", ENGINE_TIMEOUT)
    server.player, server.interval = args.player, args.interval
    server.keep_voice_file, server.convert_to_mp3 = args.keep_voice_file, args.convert_to_mp3
    server.main_style, server.sub_style = args.main, args.sub
    server.names = Uuid7()
    speech_stop = threading.Event()
    server.speech_thread = threading.Thread(target=speech_loop, args=(server, speech_stop),
                                            daemon=True)
    server.speech_thread.start()
    stop, worker = start_queues(server)
    text_stop, text_worker = start_text_worker(
        server, lambda file, event: process_text(server, file, event), LOG
    )
    LOG.info("VOICE API listening on %s:%d", *server.server_address)
    log_web_ui(LOG, server)
    instance.on_replace(server.shutdown)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOG.info("Stopping VOICE API")
    finally:
        server.server_close()
        text_stop.set()
        text_worker.join(timeout=JOIN_TIMEOUT)
        if text_worker.is_alive():
            LOG.warning("Text worker did not stop within %ss; shutting down anyway", JOIN_TIMEOUT)
        stop.set()
        worker.join(timeout=JOIN_TIMEOUT)
        if worker.is_alive():
            LOG.warning("Queue worker did not stop within %ss; shutting down anyway", JOIN_TIMEOUT)
        speech_stop.set()
        server.speech_thread.join(timeout=JOIN_TIMEOUT)
        if server.speech_thread.is_alive():
            LOG.warning("Speech worker did not stop within %ss; shutting down anyway", JOIN_TIMEOUT)


if __name__ == "__main__":
    main()
