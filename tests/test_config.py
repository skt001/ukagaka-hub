import contextlib
import importlib.util
import io
import os
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hub = load("hub")
irc = load("irc")
sstp = load("sstp")
voice = load("voice")


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        previous = os.getcwd()
        os.chdir(self.directory.name)
        self.addCleanup(os.chdir, previous)
        self.path = Path(".ukagaka")
        # Point the home candidates at an empty directory so a real
        # ~/.ukagaka on the test machine cannot leak into these tests.
        self.home = Path(self.directory.name) / "home"
        self.home.mkdir()
        env = patch.dict(os.environ, {"HOME": str(self.home),
                                      "USERPROFILE": str(self.home)})
        env.start()
        self.addCleanup(env.stop)

    def test_unconfigured_irc_uses_guided_defaults(self):
        args = irc.parse_args([])
        self.assertRegex(args.nick, r"^[a-z]{6}$")
        self.assertEqual(args.username, "Ukagaka_HUB")
        self.assertEqual(args.channel, ["#ukagaka-hub"])
        self.assertEqual(args.interval, 2)
        self.assertEqual(args.connect_timeout, 15)
        self.assertEqual(args.command_timeout, 10)
        self.assertEqual(irc.parse_args(["--command-timeout", "3.5"]).command_timeout, 3.5)
        self.assertEqual(irc.parse_args(["--interval", "0.5"]).interval, 0.5)
        self.assertEqual((args.server, args.port, args.tls), ("dh.ircnet.ne.jp", 6697, True))
        self.assertEqual((args.listen_host, args.listen_port), ("0.0.0.0", 8091))
        self.assertEqual((args.client_host, args.client_port), ("0.0.0.0", 16667))
        self.assertEqual(hub.parse_args([]).listen_port, 8090)
        hub_args = hub.parse_args([])
        self.assertEqual((hub_args.use_voice, hub_args.use_irc, hub_args.irc_target),
                         (True, True, "#ukagaka-hub"))
        self.assertEqual((hub_args.irc_mode, hub_args.irc_interval), ("plain", 1.0))
        self.assertEqual((hub_args.voice_scope_0, hub_args.voice_scope_1), (108, 3))
        sstp_args = sstp.parse_args([])
        self.assertEqual(
            (sstp_args.client_host, sstp_args.client_port, sstp_args.target_port),
            ("0.0.0.0", 9801, 9821),
        )
        voice_args = voice.parse_args([])
        self.assertEqual(
            (voice_args.keep_voice_file, voice_args.convert_to_mp3),
            (False, False),
        )
        self.assertEqual(voice_args.default_model_id, 108)

    def test_shared_config_and_cli_precedence(self):
        self.path.write_text(
            """\
[irc]
server = "server.example"
port = 7777
tls = false
nick = "configured"
username = "user"
realname = "real"
channel = ["#one", "#two"]
password_env = "IRC_PASS"
client_host = "localhost"
client_port = 16668
listen_host = "localhost"
listen_port = 9001
hub_url = "http://localhost:9000"
hub_timeout = 4.5
command_timeout = 6.5
connect_timeout = 3.5
[hub]
listen_host = "localhost"
listen_port = 9000
sstp_url = "http://localhost:9002"
irc_mode = "raw"
irc_interval = 0.5
timeout = 4.5
forward_private = false
[sstp]
listen_host = "localhost"
listen_port = 9002
target_host = "ghost"
target_port = 9802
client_host = "localhost"
client_port = 9804
client_timeout = 2.5
sender = "sender"
charset = "shift_jis"
timeout = 4.5
""", encoding="utf-8")
        args = irc.parse_args(["--nick", "override", "--channel", "#override", "--tls"])
        self.assertEqual(
            (args.server, args.port, args.tls, args.nick, args.username, args.realname),
            ("server.example", 7777, True, "override", "user", "real"),
        )
        self.assertEqual(args.channel, ["#override"])
        self.assertEqual(
            (args.password_env, args.client_host, args.client_port, args.hub_url,
             args.hub_timeout, args.connect_timeout, args.command_timeout),
            ("IRC_PASS", "localhost", 16668, "http://localhost:9000", 4.5, 3.5, 6.5),
        )
        self.assertEqual((args.listen_host, args.listen_port), ("localhost", 9001))
        self.assertEqual(irc.parse_args(["--listen-port", "9003"]).listen_port, 9003)
        hub_args = hub.parse_args(["--listen-port", "9001", "--forward-private"])
        self.assertEqual(
            (hub_args.listen_host, hub_args.listen_port, hub_args.sstp_url,
             hub_args.timeout, hub_args.forward_private),
            ("localhost", 9001, "http://localhost:9002", 4.5, True),
        )
        self.assertEqual((hub_args.irc_mode, hub_args.irc_interval), ("raw", 0.5))
        override = hub.parse_args(["--irc-mode", "plain", "--irc-interval", "0"])
        self.assertEqual((override.irc_mode, override.irc_interval), ("plain", 0.0))
        sstp_args = sstp.parse_args(["--target-port", "9803"])
        self.assertEqual(
            (sstp_args.listen_host, sstp_args.listen_port, sstp_args.target_host,
             sstp_args.target_port, sstp_args.client_host, sstp_args.client_port,
             sstp_args.client_timeout, sstp_args.sender, sstp_args.charset,
             sstp_args.timeout),
            ("localhost", 9002, "ghost", 9803, "localhost", 9804, 2.5,
             "sender", "shift_jis", 4.5),
        )

    def test_configured_nick_keeps_default_username_and_channel(self):
        self.path.write_text('[irc]\nnick = "fixed"\n', encoding="utf-8")
        args = irc.parse_args([])
        self.assertEqual(args.nick, "fixed")
        self.assertEqual(args.username, "Ukagaka_HUB")
        self.assertEqual(args.channel, ["#ukagaka-hub"])

    def test_delivery_flags_use_config_and_cli_precedence(self):
        self.path.write_text(
            "[irc]\nuse_hub = false\n[hub]\nuse_sstp = false\nuse_voice = false\nuse_irc = true\n"
            "[sstp]\nuse_target = false\nuse_hub = false\n",
            encoding="utf-8",
        )
        self.assertFalse(irc.parse_args([]).use_hub)
        self.assertTrue(irc.parse_args(["--use-hub"]).use_hub)
        self.assertFalse(hub.parse_args([]).use_sstp)
        self.assertTrue(hub.parse_args(["--use-sstp"]).use_sstp)
        self.assertFalse(hub.parse_args([]).use_voice)
        self.assertTrue(hub.parse_args(["--use-voice"]).use_voice)
        self.assertTrue(hub.parse_args([]).use_irc)
        self.assertFalse(hub.parse_args(["--no-use-irc"]).use_irc)
        args = sstp.parse_args(["--use-target", "--no-use-hub"])
        self.assertTrue(args.use_target)
        self.assertFalse(args.use_hub)
        self.assertFalse(sstp.parse_args([]).use_target)
        self.assertFalse(sstp.parse_args([]).use_hub)
        self.assertTrue(sstp.parse_args(["--use-hub"]).use_hub)
        self.path.write_text('[sstp]\nuse_voice = true\n', encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            sstp.parse_args([])

        self.path.write_text('[irc]\nuse_hub = "false"\n', encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            irc.parse_args([])
        self.path.write_text('[irc]\nhub_url = ""\n', encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            irc.parse_args([])

    def test_hub_irc_mode_and_interval_invalid_values_fail(self):
        for contents, argv in (
            ('[hub]\nirc_mode = "bogus"\n', []),
            ('[hub]\nirc_interval = -1\n', []),
            ('', ["--irc-mode", "bogus"]),
            ('', ["--irc-interval", "-1"]),
        ):
            self.path.write_text(contents, encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                hub.parse_args(argv)

    def test_voice_scope_and_default_model_id_config_and_invalid_values(self):
        self.path.write_text(
            '[hub]\nvoice_scope_0 = 42\nvoice_scope_1 = 43\n'
            '[voice]\ndefault_model_id = 44\n',
            encoding="utf-8")
        self.assertEqual((hub.parse_args([]).voice_scope_0,
                          hub.parse_args([]).voice_scope_1), (42, 43))
        self.assertEqual(voice.parse_args([]).default_model_id, 44)
        self.assertEqual(
            hub.parse_args(["--voice-scope-0", "0", "--voice-scope-1", "1"])
            .voice_scope_0, 0)
        self.assertEqual(
            hub.parse_args(["--voice-scope-0", "0", "--voice-scope-1", "1"])
            .voice_scope_1, 1)
        self.assertEqual(voice.parse_args(["--default-model-id", "0"])
                         .default_model_id, 0)
        for contents, argv, parse in (
            ('[hub]\nvoice_scope_0 = -1\n', [], hub.parse_args),
            ('[hub]\nvoice_scope_1 = -1\n', [], hub.parse_args),
            ('', ["--voice-scope-0", "-1"], hub.parse_args),
            ('', ["--voice-scope-1", "-1"], hub.parse_args),
            ('[voice]\ndefault_model_id = -1\n', [], voice.parse_args),
            ('', ["--default-model-id", "-1"], voice.parse_args),
            ('[hub]\nvoice_scope_0 = true\n', [], hub.parse_args),
            ('[voice]\ndefault_model_id = true\n', [], voice.parse_args),
            ('[voice]\nmain = 108\n', [], voice.parse_args),
            ('[voice]\nsub = 3\n', [], voice.parse_args),
        ):
            self.path.write_text(contents, encoding="utf-8")
            with self.subTest(contents=contents, argv=argv), \
                    contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                parse(argv)

    def test_irc_command_timeout_invalid_values_fail(self):
        for contents, argv in (
            ('[irc]\ncommand_timeout = 0\n', []),
            ('[irc]\ncommand_timeout = -1\n', []),
            ('', ["--command-timeout", "0"]),
            ('', ["--command-timeout", "-1"]),
        ):
            self.path.write_text(contents, encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                irc.parse_args(argv)

    def test_hub_timeout_default_exceeds_irc_command_timeout_default(self):
        hub_args = hub.parse_args([])
        irc_args = irc.parse_args([])
        self.assertEqual(hub_args.timeout, 15)
        self.assertGreater(hub_args.timeout, irc_args.command_timeout)
        for name in ("sample-local.ukagaka", "sample-lan.ukagaka"):
            with self.subTest(sample=name):
                with (ROOT / name).open("rb") as file:
                    sample = tomllib.load(file)
                self.assertEqual(sample["hub"]["timeout"], hub_args.timeout)
                self.assertGreater(
                    sample["hub"]["timeout"], sample["irc"]["command_timeout"])

    def test_auto_features_default_off_cli_replaces_config_and_invalid_values_fail(self):
        args = irc.parse_args([])
        self.assertEqual(args.auto, [])
        self.assertEqual(
            (args.rejoin_delay, args.rejoin_max_attempts, args.invite_cooldown), (10, 5, 60))

        self.path.write_text(
            '[irc]\nauto = ["rejoin", "op", "op-retake"]\nrejoin_delay = 3\n'
            'rejoin_max_attempts = 2\ninvite_cooldown = 7\n', encoding="utf-8")
        args = irc.parse_args([])
        self.assertEqual(args.auto, ["rejoin", "op", "op-retake"])
        self.assertEqual(
            (args.rejoin_delay, args.rejoin_max_attempts, args.invite_cooldown), (3, 2, 7))
        # Any --auto on the command line replaces the config list wholesale.
        self.assertEqual(irc.parse_args(["--auto", "join-invite"]).auto, ["join-invite"])
        self.assertEqual(irc.parse_args(["--auto", "op", "--auto", "rejoin"]).auto,
                         ["op", "rejoin"])
        self.assertEqual(irc.parse_args(["--auto", "op", "--auto", "op"]).auto, ["op"])
        self.assertEqual(irc.parse_args(["--auto", "op-retake"]).auto, ["op-retake"])

        for config in ('[irc]\nauto = ["bogus"]\n', '[irc]\nauto = [1]\n', '[irc]\nauto = "rejoin"\n',
                       '[irc]\nrejoin_delay = -1\n', '[irc]\ninvite_cooldown = -0.5\n',
                       '[irc]\nrejoin_max_attempts = -1\n', '[irc]\nrejoin_max_attempts = 2.5\n'):
            self.path.write_text(config, encoding="utf-8")
            with self.subTest(config=config.strip()), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                irc.parse_args([])
        self.path.unlink()
        for argv in (["--auto", "bogus"], ["--auto", "all"], ["--rejoin-delay", "-1"],
                     ["--invite-cooldown", "-1"], ["--rejoin-max-attempts", "-1"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                irc.parse_args(argv)

    def test_unconfigured_start_logs_connection_settings(self):
        with patch.object(sys, "argv", ["irc.py"]), \
             patch.object(irc.IRC, "run", new=lambda self: None), \
             patch.object(irc.asyncio, "run", side_effect=lambda coroutine: coroutine.close()), \
             patch.object(irc, "service_instance"), \
             patch.object(irc, "setup_logging"), \
             self.assertLogs("irc", level="INFO") as logs:
            irc.main()
        self.assertRegex(
            logs.output[0],
            r"server=dh\.ircnet\.ne\.jp port=6697 TLS=True nick=([a-z]{6}) username=Ukagaka_HUB channels=#ukagaka-hub",
        )

    def test_invalid_or_explicitly_missing_config_fails(self):
        for module in (hub, irc, sstp, voice):
            with self.subTest(module=module.__name__), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    module.parse_args(["--config", "missing.ukagaka"])
        self.path.write_text("[hub]\nforward_private = 'false'\n", encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            hub.parse_args([])
        self.path.write_text("[irc]\nchannel = [1]\n", encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            irc.parse_args([])
        self.path.write_text("[sstp\n", encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            sstp.parse_args([])

    def test_invalid_urls_and_unknown_sections_fail_consistently(self):
        cases = (
            (hub, '[hub]\nsstp_url = "http:///"\n'),
            (irc, '[irc]\nhub_url = "https://"\n'),
            (sstp, '[sstp]\nhub_url = "voice.local"\n'),
            (hub, '[hub]\nvoice_url = "voice.local"\n'),
            (hub, '[hub]\nirc_url = "voice.local"\n'),
            (voice, '[voice]\nengine = "http:///"\n'),
        )
        for module, config in cases:
            self.path.write_text(config, encoding="utf-8")
            with self.subTest(module=module.__name__), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    module.parse_args([])
        self.path.write_text("[typo]\nlisten_port = 9999\n", encoding="utf-8")
        for module in (hub, irc, sstp, voice):
            with self.subTest(module=module.__name__, section="typo"), \
                    contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    module.parse_args([])

    def test_peer_urls_reject_query_fragment_userinfo_and_whitespace(self):
        cases = (
            (hub, '[hub]\nsstp_url = "http://127.0.0.1:8092?x=1"\n'),
            (irc, '[irc]\nhub_url = "http://127.0.0.1:8090#frag"\n'),
            (hub, '[hub]\nvoice_url = "http://user:pass@127.0.0.1:8093"\n'),
            (sstp, '[sstp]\nhub_url = "http://127.0.0.1:8090?x=1"\n'),
            (voice, '[voice]\nengine = "http://127.0.0.1:50021?x=1"\n'),
            (hub, '[hub]\nsstp_url = "http://127.0.0.1:8092?"\n'),
        )
        for module, config in cases:
            self.path.write_text(config, encoding="utf-8")
            with self.subTest(module=module.__name__, config=config.strip()), \
                    contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    module.parse_args([])

    def test_listen_and_target_hosts_reject_whitespace(self):
        cases = (
            (hub, ["--listen-host", "127.0.0.1 evil"]),
            (irc, ["--listen-host", "local host"]),
            (irc, ["--client-host", "local host"]),
            (sstp, ["--listen-host", "local host"]),
            (sstp, ["--target-host", "local host"]),
            (sstp, ["--client-host", "local host"]),
            (voice, ["--listen-host", "local host"]),
        )
        for module, argv in cases:
            with self.subTest(module=module.__name__, argv=argv), \
                    contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    module.parse_args(argv)

    def test_explicit_config_does_not_merge_default_file(self):
        self.path.write_text('[hub]\nlisten_port = 1234\n', encoding="utf-8")
        Path("other.ukagaka").write_text("[hub]\n", encoding="utf-8")
        self.assertEqual(hub.parse_args(["--config", "other.ukagaka"]).listen_port, 8090)

    def test_home_config_is_fallback_and_current_directory_wins(self):
        home_path = self.home / ".ukagaka"
        home_path.write_text("[hub]\nlisten_port = 9100\n", encoding="utf-8")
        args = hub.parse_args([])
        self.assertEqual(args.listen_port, 9100)
        self.assertEqual(Path(args.config_path), home_path)
        self.assertEqual(len(args.config_checked), 2)
        self.path.write_text("[hub]\nlisten_port = 9101\n", encoding="utf-8")
        self.assertEqual(hub.parse_args([]).listen_port, 9101)

    def test_explicit_missing_and_invalid_local_config_do_not_fall_back(self):
        (self.home / ".ukagaka").write_text("[hub]\nlisten_port = 9100\n",
                                            encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            hub.parse_args(["--config", "missing.ukagaka"])
        self.path.write_text("[hub\n", encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            hub.parse_args([])

    def test_local_sample_loads_for_every_service_and_narrows_listen_only(self):
        listen_keys = {"listen_host", "client_host"}
        with (ROOT / "sample-local.ukagaka").open("rb") as file:
            local = tomllib.load(file)
        self.assertEqual(
            {(section, key) for section, values in local.items()
             for key in values if key in listen_keys},
            {("irc", "client_host"), ("irc", "listen_host"), ("hub", "listen_host"),
             ("sstp", "listen_host"), ("sstp", "client_host"), ("voice", "listen_host")},
        )
        for section, values in local.items():
            for key, value in values.items():
                if key in listen_keys:
                    self.assertEqual(value, "127.0.0.1", f"{section}.{key}")
        self.assertTrue(local["hub"]["use_irc"])
        for module in (hub, irc, sstp, voice):
            with self.subTest(module=module.__name__):
                args = module.parse_args(
                    ["--config", str(ROOT / "sample-local.ukagaka")])
                self.assertEqual(args.listen_host, "127.0.0.1")
                if hasattr(args, "client_host"):
                    self.assertEqual(args.client_host, "127.0.0.1")
        defaults = hub.parse_args([])
        self.assertEqual(
            (defaults.listen_host, defaults.use_sstp,
             defaults.use_voice, defaults.use_irc),
            ("0.0.0.0", True, True, True),
        )

    def test_lan_sample_loads_for_every_service_and_widens_listen_only(self):
        listen_keys = {"listen_host", "client_host"}
        with (ROOT / "sample-lan.ukagaka").open("rb") as file:
            lan = tomllib.load(file)
        with (ROOT / "sample-local.ukagaka").open("rb") as file:
            local = tomllib.load(file)
        self.assertEqual(
            {(section, key) for section, values in lan.items()
             for key in values if key in listen_keys},
            {("irc", "client_host"), ("irc", "listen_host"), ("hub", "listen_host"),
             ("sstp", "listen_host"), ("sstp", "client_host"), ("voice", "listen_host")},
        )
        for section, values in lan.items():
            for key, value in values.items():
                if key in listen_keys:
                    self.assertEqual(value, "0.0.0.0", f"{section}.{key}")
        def without_listen(data):
            return {section: {key: value for key, value in values.items()
                              if key not in listen_keys}
                    for section, values in data.items()}
        self.assertEqual(without_listen(lan), without_listen(local))
        self.assertTrue(lan["hub"]["use_irc"])
        for module in (hub, irc, sstp, voice):
            with self.subTest(module=module.__name__):
                args = module.parse_args(
                    ["--config", str(ROOT / "sample-lan.ukagaka")])
                self.assertEqual(args.listen_host, "0.0.0.0")
                if hasattr(args, "client_host"):
                    self.assertEqual(args.client_host, "0.0.0.0")

    def test_standalone_samples_load_for_their_service(self):
        cases = (
            ("sample-irc.ukagaka", irc, "irc", {"use_hub": False}),
            ("sample-sstp.ukagaka", sstp, "sstp",
             {"use_target": True, "use_hub": False}),
            ("sample-voice.ukagaka", voice, "voice", {}),
        )
        for name, module, section, flags in cases:
            with self.subTest(sample=name):
                with (ROOT / name).open("rb") as file:
                    data = tomllib.load(file)
                self.assertEqual(set(data), {section})
                for key, value in data[section].items():
                    if key in ("listen_host", "client_host"):
                        self.assertEqual(value, "127.0.0.1", f"{section}.{key}")
                args = module.parse_args(["--config", str(ROOT / name)])
                self.assertEqual(args.listen_host, "127.0.0.1")
                if hasattr(args, "client_host"):
                    self.assertEqual(args.client_host, "127.0.0.1")
                for key, value in flags.items():
                    self.assertEqual(getattr(args, key), value, key)
        sstp_args = sstp.parse_args(
            ["--config", str(ROOT / "sample-sstp.ukagaka")])
        self.assertEqual((sstp_args.target_host, sstp_args.target_port),
                         ("127.0.0.1", 9821))
        self.assertEqual((sstp_args.client_host, sstp_args.client_port),
                         ("127.0.0.1", 9801))
        voice_args = voice.parse_args(
            ["--config", str(ROOT / "sample-voice.ukagaka")])
        self.assertEqual(voice_args.default_model_id, 108)


if __name__ == "__main__":
    unittest.main()
