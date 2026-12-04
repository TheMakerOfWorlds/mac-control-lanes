import contextlib
import fcntl
import importlib
import io
import json
import os
from pathlib import Path
import queue
import select
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))
import client_sync
import doctor
import launch
import settings


class LanesTest(unittest.TestCase):
    def setUp(self):
        self.sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(self.sandbox.cleanup)
        self.home = Path(self.sandbox.name).resolve()
        self.env = {
            "HOME": str(self.home),
            "PATH": os.environ["PATH"],
            "MCL_PYTHON": sys.executable,
            "TMPDIR": str(self.home),
        }
        self.config = self.home / ".config/mac-control-lanes/config.toml"
        self.config.parent.mkdir(parents=True)
        self.config.write_bytes((ROOT / "config.example.toml").read_bytes())

    def test_dry_run_is_read_only_and_detects_clients(self):
        paths = [
            ".claude.json",
            ".codex/config.toml",
            ".gemini/settings.json",
            ".gemini/antigravity/mcp_config.json",
            "Library/Application Support/Claude/claude_desktop_config.json",
            ".t3/userdata/providers/antigravity/fixture/config/mcp_config.json",
        ]
        for filename in paths:
            path = self.home / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# existing\n" if path.suffix == ".toml" else '{"existing":true}')

        def snapshot():
            return {p: p.read_bytes() if p.is_file() else None for p in self.home.rglob("*")}

        before = snapshot()
        for _ in range(2):
            result = subprocess.check_output([str(ROOT / "install.sh"), "--dry-run"], env=self.env, text=True)
            self.assertIn("Dry run complete", result)
            self.assertIn("peekaboo", result)
            self.assertIn("chrome-main", result)
            for path in paths:
                self.assertIn(str(self.home / path), result)
            self.assertIn(str(self.home / ".t3/userdata/providers/antigravity/fixture/GEMINI.md"), result)
        self.assertEqual(snapshot(), before)

    def test_dry_run_honors_claude_config_dir_and_codex_home(self):
        claude_dir = self.home / "alt/claude"
        codex_home = self.home / "alt/codex"
        claude_dir.mkdir(parents=True)
        codex_home.mkdir(parents=True)
        env = {**self.env, "CLAUDE_CONFIG_DIR": str(claude_dir), "CODEX_HOME": str(codex_home)}
        result = subprocess.check_output([str(ROOT / "install.sh"), "--dry-run"], env=env, text=True)
        self.assertIn(str(claude_dir / ".claude.json"), result)
        self.assertIn(str(codex_home / "config.toml"), result)
        self.assertFalse((claude_dir / ".claude.json").exists())

    def test_codex_render_keeps_user_fields_on_managed_servers(self):
        servers = {"chrome-a": {"command": "/x/agent-chrome-mcp", "args": ["a"]}}
        first = client_sync.render_codex(b'model = "x"\n', servers).decode()
        edited = first.replace('args = ["a"]\n', 'args = ["a"]\nenabled = false\ndisabled_tools = ["browser_close"]\n')
        again = client_sync.render_codex(edited.encode(), servers)
        row = tomllib.loads(again.decode())["mcp_servers"]["chrome-a"]
        self.assertIs(row["enabled"], False)
        self.assertEqual(row["disabled_tools"], ["browser_close"])
        self.assertEqual(client_sync.render_codex(again, servers), again)

    def test_client_merges_preserve_and_backup_originals(self):
        cfg = settings.load(ROOT / "config.example.toml")
        for kind, render, old in [
            ("json", lambda raw, srv: client_sync.render_json(raw, srv), b'{"theme":"dark","mcpServers":{"mine":{"command":"mine"}}}'),
            ("toml", lambda raw, srv: client_sync.render_codex(raw, srv), b'# keep this comment\n[features]\nflag = true\n[mcp_servers.mine]\ncommand = "mine"\n'),
        ]:
            servers = settings.lanes(cfg)
            path = self.home / ("client." + kind)
            path.write_bytes(old)
            merged = render(old, servers)
            with patch.object(client_sync, "CONF", self.home / kind):
                client_sync.apply([(path, old, merged)])
                client_sync.apply([(path, merged, render(merged, servers))])
            self.assertEqual(path.read_bytes(), merged)
            self.assertEqual(render(merged, servers), merged)
            backups = list((self.home / kind / "backups").iterdir())
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), old)
            self.assertEqual(backups[0].stat().st_mode & 0o777, 0o600)
            if kind == "toml":
                self.assertIn(old, merged)
                self.assertEqual(tomllib.loads(merged.decode())["mcp_servers"]["mine"]["command"], "mine")
            else:
                self.assertEqual(json.loads(merged)["theme"], "dark")
            del servers["chrome-main"]
            self.assertNotIn(b"chrome-main", render(merged, servers))

        # Empty 0-byte JSON files merge cleanly
        self.assertIn("peekaboo", json.loads(client_sync.render_json(b"", settings.lanes(cfg)))["mcpServers"])

        # GEMINI.md preserves user rules and includes the bug-to-PR line
        existing_md = b"# Custom user notes\nKeep me.\n"
        merged_md = client_sync.render_gemini_md(existing_md, cfg)
        self.assertIn(b"Keep me.", merged_md)
        self.assertIn(b"open a PR to TheMakerOfWorlds/mac-control-lanes", merged_md)
        self.assertEqual(client_sync.render_gemini_md(merged_md, cfg), merged_md)

    def test_collision_and_stale_file(self):
        servers = settings.lanes({})
        with self.assertRaises(ValueError):
            client_sync.render_codex(b'[mcp_servers.peekaboo]\ncommand="someone-else"\n', servers)
        with self.assertRaises(ValueError):
            client_sync.render_json(b'{"mcpServers":{"peekaboo":{"command":"someone-else"}}}', servers)
        path = self.home / "changed"
        path.write_bytes(b"concurrent edit")
        with self.assertRaises(ValueError):
            client_sync.apply([(path, b"original", b"update")])
        self.assertEqual(path.read_bytes(), b"concurrent edit")

    def test_remote_routing_and_bad_directories(self):
        cfg = self.config.read_text()
        self.config.write_text(cfg + '\n[remotes.studio]\nssh_host="desk"\nprofiles=["other"]\n')
        servers = settings.lanes(settings.load(self.config))
        self.assertEqual(servers["chrome-studio-other"]["args"], ["studio", "chrome", "other"])
        self.assertEqual(servers["peekaboo-studio"]["args"], ["studio", "desktop"])
        self.config.write_text(cfg.replace('"Default"', '"../outside"'))
        with self.assertRaises(ValueError):
            settings.load(self.config)

    def test_custom_lane_names_and_paths(self):
        custom = self.home / "custom.toml"
        custom.write_text(
            'engine = "patchright"\n'
            'local_prefix = "local"\n'
            '[paths]\n'
            'tokens_dir = "~/.config/legacy/chrome-tokens"\n'
            'peekaboo_app = "/Applications/Peekaboo.app"\n'
            '[profiles.personal]\n'
            'directory = "Profile 10"\n'
            'label = "Primary"\n'
            'lane = "chrome-custom"\n'
            'summary = ""\n'
            '[profiles.work]\n'
            'directory = "Profile 11"\n'
            'label = "Work"\n'
            'summary = "work tasks"\n'
            '[remotes.desk]\n'
            'ssh_host = "desk"\n'
            'label = "Desk Mac"\n'
            'profiles = ["personal"]\n'
            '[remotes.desk.profile_details.personal]\n'
            'directory = "Profile 12"\n'
            'label = "Primary"\n'
        )
        cfg = settings.load(custom)
        servers = settings.lanes(cfg)
        self.assertIn("peekaboo-local", servers)
        self.assertIn("chrome-custom", servers)
        self.assertEqual(servers["chrome-custom"]["args"], ["personal"])
        self.assertIn("chrome-local-work", servers)
        self.assertEqual(servers["chrome-local-work"]["args"], ["work"])
        md = client_sync.render_gemini_md(b"", cfg).decode()
        self.assertIn("- `peekaboo-local`:", md)
        self.assertIn("- `chrome-custom`: Chrome, Primary, Profile 10 on this Mac", md)
        self.assertIn("- `chrome-local-work`: Chrome, Work (work tasks), Profile 11 on this Mac", md)
        self.assertIn("- `chrome-desk-personal`: Chrome, Primary, Profile 12 on the other Mac, may be offline", md)
        paths = settings.resolved_paths(cfg)
        self.assertEqual(paths["peekaboo_app"], Path("/Applications/Peekaboo.app"))
        self.assertEqual(paths["tokens_dir"], Path("~/.config/legacy/chrome-tokens").expanduser())

    def test_headless_worker_registration_and_launch(self):
        self.config.write_text('desktop = false\nlocal_prefix = "lab"\n[workers.work]\nlabel="Batch"\nuse="QA"\n')
        cfg = settings.load(self.config)
        servers = settings.lanes(cfg)
        self.assertEqual(list(servers), ["lab-chrome-headless-work", "chrome-lab-headless"])
        self.assertEqual(servers["lab-chrome-headless-work"], {
            "command": str(settings.BIN / "agent-chrome-mcp"), "args": ["--worker", "work"],
        })
        data = self.home / "data"
        data.mkdir(mode=0o700)
        (data / "runtime.json").write_text('{"node":"/fixture/node"}')
        with (patch.object(settings, "DATA", data), patch.object(settings, "CHROME", self.home / "Chrome"),
              patch.multiple(launch, DATA=data, DEPS=data / "deps", load=lambda **_: cfg),
              patch.object(launch, "run_pruner"), patch.object(os, "umask"), patch.object(os, "execve") as execute,
              patch.dict(os.environ, {"PLAYWRIGHT_MCP_EXTENSION_TOKEN": "fixture", "NODE_OPTIONS": "--require=bad",
                                      "PLAYWRIGHT_MCP_CDP_ENDPOINT": "not-for-workers"})):
            for size in ("1440x900", "800x600"):
                if size != "1440x900":
                    cfg["workers"]["work"]["viewport"] = size
                launch.run("chrome", ["--worker", "work"])
                node, args, env = execute.call_args.args
                profile, output = settings.worker_paths(cfg, "work")
                self.assertEqual(profile, data / "workers/work/profile")
                self.assertEqual(args, [node, str(data / "deps/node_modules/patchright-core/lib/entry/mcp.js"),
                                       "--browser", "chrome", "--headless", "--user-data-dir", str(profile),
                                       "--viewport-size", size, "--output-dir", str(output),
                                       "--output-max-size", "209715200", "--sandbox"])
                self.assertEqual(node, "/fixture/node")
                self.assertFalse(any(k.startswith(("PLAYWRIGHT_", "AGENT_", "NODE_")) for k in env))
                for path in (profile, profile.parent, profile.parent.parent, output, output.parent):
                    self.assertEqual(path.stat().st_mode & 0o777, 0o700)

    def test_worker_rejects_invalid_config_collisions_and_unsafe_paths(self):
        for text in ('desktop="false"', 'allow_foreground=1', 'chrome_transport="bad"',
                     'engine="playwright"\nchrome_transport="cdp"', 'workers=[]', '[workers.ci]\nlabel=1',
                     '[workers.ci]\nuse=[]', '[workers."../bad"]', '[workers.work]\nviewport="0x900"',
                     '[workers.work]\nviewport="800,600"', '[workers.work]\nviewport=123'):
            self.config.write_text(text)
            with self.subTest(text=text), self.assertRaises(ValueError):
                settings.load(self.config)
        cfg = {"workers": {"work": {}}}
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            settings.lanes({**cfg, "profiles": {"headless-work": {}}})
        chrome = self.home / "Chrome"
        chrome.mkdir(mode=0o700)
        data = self.home / "data"
        data.mkdir(mode=0o700)
        with patch.object(settings, "CHROME", chrome), patch.object(settings, "DATA", data):
            for target in ("workers", "workers/work", "workers/work/profile", "browser-output/chrome-headless-work"):
                path = data / target
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                path.symlink_to(chrome, target_is_directory=True)
                with self.subTest(target=target), self.assertRaises(ValueError):
                    settings.worker_paths(cfg, "work", create=True)
                path.unlink()
            for name in ("Chrome", "CHROME"):
                with patch.object(settings, "DATA", self.home / name / "lanes"), self.assertRaisesRegex(ValueError, "overlaps"):
                    settings.worker_paths(cfg, "work", create=True)
        self.assertEqual(list(chrome.iterdir()), [])
        alias = self.home / "alias"
        alias.symlink_to(data, target_is_directory=True)
        for root in (alias, data):
            data.chmod(0o777)
            with patch.object(settings, "DATA", root), self.assertRaises(ValueError):
                settings.worker_paths(cfg, "work", create=True)
        with (patch.object(settings, "CHROME", self.home / "Caf\u00e9"),
              patch.object(settings, "DATA", self.home / "CAFE\u0301" / "lanes"), self.assertRaisesRegex(ValueError, "overlaps")):
            settings.worker_paths(cfg, "work", create=True)

    def test_desktop_authority_and_lazy_bridge_check(self):
        for opt, flag, expect_fg in (({}, "--peekaboo", True), ({"allow_foreground": False}, "--peekaboo-background", False)):
            with (self.subTest(opt=opt), patch.dict(os.environ, self.env, clear=True),
                  patch.object(launch, "load", return_value=opt), patch.object(launch, "run_pruner"),
                  patch.object(launch, "peekaboo_bridge_running", return_value=True) as bridge,
                  patch.object(os, "umask"), patch.object(os, "execv") as execute):
                launch.run("desktop", [])
                bridge.assert_not_called()
                args = execute.call_args.args[1]
                self.assertEqual(args[args.index("peekaboo"):], ["peekaboo", flag, "--", *launch.python("launch.py"), "desktop-backend"])
                launch.run("desktop-backend", [])
                self.assertTrue(bridge.called)
                child = execute.call_args.args[1]
                self.assertIn("--bridge-socket", child)
                for setting in ("--allow-foreground", "--allow-temporary-clipboard"):
                    self.assertEqual(setting in child, expect_fg)
        with (patch.object(launch, "load", return_value={"desktop": False}), patch.dict(os.environ, self.env, clear=True),
              patch.object(os, "umask"), patch.object(launch, "peekaboo_bridge_running") as bridge):
            for kind in ("desktop", "desktop-backend"):
                with self.assertRaisesRegex(ValueError, "Desktop lane disabled"):
                    launch.run(kind, [])
            bridge.assert_not_called()

    def test_short_playwright_socket_path(self):
        sock = self.home / "sockets"
        with patch.object(launch, "Path", return_value=sock) as factory:
            for env in ({"TMPDIR": "x" * 60}, {"TMPDIR": "x" * 61, "PWTEST_SOCKETS_DIR": ""}):
                launch._ensure_short_pw_sockets_dir(env)
            factory.assert_not_called()
            env = {"TMPDIR": "x" * 61}
            launch._ensure_short_pw_sockets_dir(env)
            factory.assert_called_once_with(f"/tmp/mcl-pw-{os.getuid()}")
            self.assertEqual(env["PWTEST_SOCKETS_DIR"], str(sock))
            self.assertEqual(sock.stat().st_mode & 0o777, 0o700)
            sock.chmod(0o755)
            with self.assertRaises(ValueError):
                launch._ensure_short_pw_sockets_dir({"TMPDIR": "x" * 61})
            sock.rmdir()
            sock.symlink_to(self.home, target_is_directory=True)
            with self.assertRaises(ValueError):
                launch._ensure_short_pw_sockets_dir({"TMPDIR": "x" * 61})

    def test_browser_only_cdp_launch_and_doctor_ignore_extension(self):
        self.config.write_text('desktop=false\nchrome_transport="cdp"\n[profiles.main]\ndirectory="Default"\n[workers.work]\n')
        cfg = settings.load(self.config)
        self.assertNotIn("peekaboo", settings.lanes(cfg))
        data = self.home / "data"
        data.mkdir(mode=0o700)
        chrome = self.home / "Chrome"
        (chrome / "Default").mkdir(parents=True)
        (self.config.parent / "chrome-tokens/Default").mkdir(parents=True)
        (data / "runtime.json").write_text('{"node":"/bin/sh"}')
        (data / "current").symlink_to(ROOT)
        for pkg, version in (("patchright-core", "1.64.3"), ("@playwright/mcp", "0.0.85")):
            manifest = data / "deps/node_modules" / pkg / "package.json"
            manifest.parent.mkdir(parents=True)
            manifest.write_text(json.dumps({"version": version}))
        for exe in ("agent-chrome-mcp", "agent-remote-mcp", "pair-chrome"):
            (data / exe).symlink_to("/bin/sh")
        with (patch.multiple(settings, DATA=data, CHROME=chrome, CONF=self.config.parent, TOKENS=self.config.parent / "chrome-tokens"),
              patch.multiple(doctor, CONFIG=self.config, CURRENT=data / "current", load=lambda **_: cfg, DATA=data,
                             HOME=self.home, NATIVE_MESSAGING_DIR=chrome / "NativeMessagingHosts", BIN=data, DEPS=data / "deps", CHROME=chrome, LAUNCHD_PLIST=data / "no-agent"),
              patch.object(sys, "platform", "darwin"), patch.object(client_sync, "plan", return_value=[]),
              patch.object(doctor, "check_helper") as helper, patch.dict(os.environ, self.env, clear=True),
              contextlib.redirect_stdout(io.StringIO()) as log):
            self.assertEqual(doctor.main(), 0, log.getvalue())
            helper.assert_not_called()
            for text in ("INFO Peekaboo skipped", "INFO Lanes Helper skipped", "Playwright Extension not required",
                         "DevToolsActivePort absent", "isolated headless worker"):
                self.assertIn(text, log.getvalue())
            with (patch.multiple(launch, DATA=data, CHROME=chrome, load=lambda **_: cfg), patch.object(launch, "run_pruner"),
                  patch.object(launch, "current_extension_token", side_effect=AssertionError("CDP read pairing token")),
                  patch.object(os, "execv"), patch.object(os, "umask")):
                os.environ["PLAYWRIGHT_MCP_EXTENSION_TOKEN"] = "obsolete"
                launch.run("chrome", ["main"])
                self.assertNotIn("PLAYWRIGHT_MCP_EXTENSION_TOKEN", os.environ)
                self.assertEqual(os.environ["AGENT_CHROME_TRANSPORT"], "cdp")
                self.assertEqual(os.environ["AGENT_CHROME_NODE"], "/bin/sh")
            cfg["chrome_transport"] = "auto"
            for status in ("connected", "listening", "pending", "absent"):
                with (self.subTest(status=status), patch.object(doctor, "check_remote_debugging", return_value=status),
                      contextlib.redirect_stdout(io.StringIO()) as out):
                    doctor.main()
                    self.assertEqual("FAIL main Playwright Extension" in out.getvalue(), status == "absent")
            with (patch.object(doctor, "check_remote_debugging", return_value="absent"),
                  patch.object(doctor.os, "listdir", side_effect=PermissionError), contextlib.redirect_stdout(io.StringIO()) as out):
                doctor.main()
                self.assertIn("Playwright Extension not checked", out.getvalue())
                self.assertNotIn("FAIL main Playwright Extension", out.getvalue())
            real_stat = Path.stat
            protected = {chrome / "Default", doctor.NATIVE_MESSAGING_DIR / f"{settings.TAB_GROUP_HOST_NAME}.json"}

            def privacy_block(path, *args, **kwargs):
                if path in protected:
                    raise PermissionError
                return real_stat(path, *args, **kwargs)

            cfg["chrome_transport"] = "cdp"
            with patch.object(Path, "stat", privacy_block), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(doctor.main(), 0, out.getvalue())
                self.assertIn("profile not checked", out.getvalue())
                self.assertIn("native host not checked", out.getvalue())

    def test_doctor_passive_port_and_authenticated_broker_states(self):
        port_file = self.home / "DevToolsActivePort"
        state = self.home / "cdp-broker.json"
        with (contextlib.redirect_stdout(io.StringIO()) as log,
              patch.object(doctor.socket, "create_connection") as tcp):
            os.mkfifo(port_file)
            doctor.check_remote_debugging(self.home, state)
            port_file.unlink()
            port_file.write_text("123\nnot-a-ws-path")
            doctor.check_remote_debugging(self.home, state)
            tcp.assert_not_called()
            port_file.write_text("123\n/devtools/browser/private-id")
            tcp.side_effect = ConnectionRefusedError
            doctor.check_remote_debugging(self.home, state)
            tcp.side_effect = None
            doctor.check_remote_debugging(self.home, state)
            token = "not-a-real-broker-token"
            state.write_text(json.dumps({"port": 456, "pid": os.getpid(), "token": token, "userDataDir": str(self.home)}))
            state.chmod(0o600)
            with patch.object(doctor.http.client, "HTTPConnection") as http:
                response = http.return_value.getresponse.return_value
                response.status = 200
                for approval in ("pending", "rejected", "connected"):
                    response.read.return_value = json.dumps({"ok": True, "pid": os.getpid(), "userDataDir": str(self.home),
                        "approvalState": approval, "connected": approval == "connected"}).encode()
                    doctor.check_remote_debugging(self.home, state)
                    http.return_value.request.assert_called_with("GET", "/health", headers={"Authorization": "Bearer " + token})
                state.chmod(0o644)
                self.assertIsNone(doctor.broker_approval(state, self.home))
                self.assertEqual(http.call_count, 3)
            for text in ("malformed", "not listening", "approval unverified", "approval pending", "approval rejected", "broker connected"):
                self.assertIn(text, log.getvalue())
            self.assertNotIn(token, log.getvalue())
            self.assertNotIn("private-id", log.getvalue())

    def test_profile_status_outside_lock_and_instructions(self):
        data = self.home / "user data #fixture"
        profile = data / "Default"
        profile.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(profile / "Cookies")) as db, db:
            db.execute("CREATE TABLE cookies(host_key,name,expires_utc,last_access_utc,creation_utc)")
            db.executemany(
                "INSERT INTO cookies VALUES (?, ?, 0, 0, 0)",
                [("example.org", "session"), ("other-example.org", "session")],
            )
        with contextlib.closing(sqlite3.connect(profile / "History")) as db, db:
            db.execute("CREATE TABLE urls(url,last_visit_time)")
            db.executemany(
                "INSERT INTO urls VALUES (?, 0)",
                [("https://example.org/private-path",), ("https://different.org/example.org",)],
            )
        registry_before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in profile.iterdir()}
        locks = self.config.parent / "locks"
        locks.mkdir()
        (locks / "fixture.lock").touch()
        messages = [
            {"id": 1, "method": "initialize"},
            {"id": 2, "method": "tools/list"},
            {
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "chrome_profile_auth_status",
                    "arguments": {"site": "example.org", "profiles": ["Main browser"]},
                },
            },
        ]
        cmd = [
            sys.executable, "-I", str(SRC / "serialized-mcp.py"), "fixture", "--chrome", "--",
            sys.executable, "-I", str(ROOT / "tests/fake-server.py"),
        ]
        with open(locks / "fixture.lock", "rb") as owner, subprocess.Popen(
            cmd,
            env=dict(self.env, AGENT_CHROME_USER_DATA_DIR=str(data)),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as proc:
            try:
                fcntl.flock(owner, fcntl.LOCK_EX)
                replies = queue.Queue()

                def read():
                    for line in proc.stdout:
                        replies.put(json.loads(line))

                threading.Thread(target=read, daemon=True).start()
                for msg in messages:
                    proc.stdin.write(json.dumps(dict(jsonrpc="2.0", **msg)) + "\n")
                proc.stdin.flush()
                batch = [replies.get(timeout=5) for _ in messages]
                result = {r["id"]: r["result"] for r in batch}
            finally:
                fcntl.flock(owner, fcntl.LOCK_UN)
                proc.stdin.close()
                proc.wait(timeout=8)
        self.assertIn("Chrome profile", result[1]["instructions"])
        self.assertIn("If your provider allows it, solve CAPTCHAs.", result[1]["instructions"])
        self.assertIn("open a PR to TheMakerOfWorlds/mac-control-lanes", result[1]["instructions"])
        self.assertNotIn("browser_wait_for", result[1]["instructions"])
        self.assertNotIn("do not solve", result[1]["instructions"].lower())
        self.assertIn("chrome_profile_auth_status", [t["name"] for t in result[2]["tools"]])
        text = result[3]["content"][0]["text"]
        self.assertNotIn("private-path", text)
        self.assertNotIn("different.org", text)
        row = json.loads(text)["profiles"][0]
        self.assertEqual((row["cookie_count"], row["history_match_count"], row["status"]), (1, 1, "likely_logged_in"))
        self.assertEqual(registry_before, {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in profile.iterdir()})

    def test_simultaneous_calls_are_serialized_by_lane(self):
        record = self.home / "actions"
        cmd = [
            sys.executable, "-I", str(SRC / "serialized-mcp.py"), "fixture", "--",
            sys.executable, "-I", str(ROOT / "tests/fake-server.py"),
        ]
        procs = [subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=self.env) for _ in range(2)]
        try:
            for proc in procs:
                call = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "sleep", "arguments": {"duration": 200, "record": str(record)}},
                }
                proc.stdin.write(json.dumps(call).encode() + b"\n")
                proc.stdin.flush()
            for proc in procs:
                output, _ = proc.communicate(timeout=8)
                self.assertIn("result", json.loads(output))
            self.assertEqual(record.read_text().splitlines(), ["start", "end", "start", "end"])
        finally:
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()

    def test_pruner_respects_age_and_ignores_symlinks(self):
        data_dir = self.home / ".local/share/mac-control-lanes"
        out_dir = data_dir / "browser-output/chrome-Default"
        out_dir.mkdir(parents=True)
        old_file = out_dir / "old.png"
        new_file = out_dir / "new.png"
        outside = self.home / "outside.txt"
        old_file.write_bytes(b"old")
        new_file.write_bytes(b"new")
        outside.write_bytes(b"keep")
        link = out_dir / "link.txt"
        link.symlink_to(outside)
        old_time = time.time() - (25 * 3600)
        os.utime(old_file, (old_time, old_time))
        subprocess.run(
            [sys.executable, "-I", str(SRC / "prune-agent-output.py"), "chrome", "chrome-Default"],
            env=dict(self.env, MCL_DATA_DIR=str(data_dir)),
            check=True,
        )
        self.assertFalse(old_file.exists())
        self.assertTrue(new_file.exists())
        self.assertTrue(outside.exists())

    def test_headless_lane_is_optional_and_never_shadows_a_profile(self):
        cfg = {"profiles": {"main": {"directory": "Default"}}}
        self.assertEqual(settings.lanes(cfg)["chrome-headless"]["args"], ["--headless"])
        self.assertNotIn("chrome-headless", settings.lanes({**cfg, "headless": False}))
        self.assertIn("chrome-mini-headless", settings.lanes({**cfg, "local_prefix": "mini"}))
        self.assertEqual(settings.lanes({"profiles": {"headless": {"directory": "Default"}}})["chrome-headless"]["args"],
                         ["headless"])
        self.assertIn("`chrome-headless`: invisible headless Chrome", client_sync.describe_lanes(cfg))
        with self.assertRaises(ValueError):
            settings._validate({"headless": "no"}, True)

    def test_headless_lane_runs_calls_in_parallel_and_notes_idle_restart(self):
        sys.path.insert(0, str(ROOT / "tests"))
        from test_runtime_robustness import RpcClient
        backend = (
            "import json, sys, time\n"
            "for line in sys.stdin:\n"
            "    req = json.loads(line)\n"
            "    if 'id' not in req:\n"
            "        continue\n"
            "    if req.get('method') == 'initialize':\n"
            "        result = {'protocolVersion': '2025-06-18', 'serverInfo': {'name': 'f', 'version': '1'}, 'capabilities': {'tools': {}}}\n"
            "    elif req.get('method') == 'tools/call':\n"
            "        result = {'content': [{'type': 'text', 'text': 'done'}]}\n"
            "    else:\n"
            "        result = {'tools': []}\n"
            "    print(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': result}), flush=True)\n"
        )
        env = dict(self.env, AGENT_HEADLESS_IDLE_TIMEOUT="0.4", MCL_LOCK_DIR=str(self.home / "locks"),
                   MCL_MCP_CACHE_DIR=str(self.home / "cache"))
        lock_dir = self.home / "locks"
        lock_dir.mkdir()
        client = RpcClient([sys.executable, "-I", str(SRC / "serialized-mcp.py"), "chrome-headless", "--headless", "--",
                            sys.executable, "-I", "-c", backend], env)
        self.addCleanup(client.close)
        client.send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                     "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
        self.assertIn("Invisible headless Chrome", client.wait_id(1)["result"]["instructions"])

        def call(req_id):
            client.send({"jsonrpc": "2.0", "id": req_id, "method": "tools/call",
                         "params": {"name": "browser_navigate", "arguments": {"url": "https://example.com/"}}})
            return [item["text"] for item in client.wait_id(req_id)["result"]["content"]]

        # Another session holding the lane lock exclusively must not block this one.
        with open(lock_dir / "chrome-headless.lock", "a+b") as other:
            fcntl.flock(other, fcntl.LOCK_SH)
            self.assertEqual(call(2), ["done"])
        time.sleep(1.5)  # idle stop
        first = call(3)
        self.assertTrue(first[0].startswith("[headless] The browser had closed"), first)
        self.assertEqual(call(4), ["done"])

    def test_pruner_coalesces_launches_without_waiting(self):
        from concurrent.futures import ThreadPoolExecutor
        import importlib
        import launch
        pruner = importlib.import_module("prune-agent-output")
        with patch.object(pruner, "DATA_ROOT", self.home), patch.object(subprocess, "Popen") as spawn:
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(launch.run_pruner, ["chrome"] * 24))
            spawn.assert_called_once()
            self.assertTrue(spawn.call_args.kwargs["start_new_session"])
            self.assertEqual(spawn.call_args.kwargs["stdin"], subprocess.DEVNULL)
            stamp = self.home / ".prune-chrome.stamp"
            os.utime(stamp, (0, 0))
            with stamp.open("rb") as guard:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                launch.run_pruner("chrome")  # a sweep is still running: skip
                spawn.assert_called_once()
            launch.run_pruner("chrome")  # stamp is old and unlocked: sweep again
            self.assertEqual(spawn.call_count, 2)

    def test_doctor_reports_missing_installation(self):
        result = subprocess.run([str(ROOT / "doctor.sh")], env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("FAIL Pinned Peekaboo", result.stdout)
        self.assertIn("WARN Lanes Helper not installed", result.stdout)
        self.assertIn("manual approval", result.stdout)

    def test_update_lock_excludes_second_process(self):
        git = self.home / "git"
        git.write_text('#!/bin/sh\ncase " $* " in *" clone "*) echo entered; read -r gate;; esac\nexit 1\n')
        git.chmod(0o700)
        env = dict(self.env, PATH=f"{self.home}:{self.env['PATH']}", MCL_GIT_PLAIN="1", MCL_REPO_URL="fixture")
        cmd = [str(ROOT / "update.sh")]
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env) as first:
            try:
                self.assertTrue(select.select([first.stdout], [], [], 5)[0])
                self.assertEqual(first.stdout.readline(), b"entered\n")
                second = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
                self.assertEqual((second.returncode, second.stdout), (0, b""))
            finally:
                first.communicate(b"done\n", timeout=5)
            self.assertEqual(first.returncode, 1)

    def test_update_and_rollback(self):
        if os.environ.get("MCL_UPDATE_LOCKED"):
            self.skipTest("nested inside update.sh")
        if not shutil.which("git"):
            self.skipTest("git not installed")
        origin = self.home / "origin.git"
        work = self.home / "work"
        data_dir = self.home / ".local/share/mac-control-lanes"
        notify_log = self.home / "notify.log"
        notify_cmd = self.home / "notify.sh"
        notify_cmd.write_text(f'#!/bin/sh\nprintf "%s | %s\\n" "$1" "$2" >> "{notify_log}"\n')
        notify_cmd.chmod(0o700)

        doctor_ok = self.home / "doctor-ok.sh"
        doctor_ok.write_text("#!/bin/sh\nexit 0\n")
        doctor_ok.chmod(0o700)
        doctor_fail = self.home / "doctor-fail.sh"
        doctor_fail.write_text("#!/bin/sh\nexit 1\n")
        doctor_fail.chmod(0o700)

        subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
        shutil.copytree(ROOT, work, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"))
        git_env = dict(
            self.env,
            GIT_AUTHOR_NAME="Test",
            GIT_AUTHOR_EMAIL="test@example.org",
            GIT_COMMITTER_NAME="Test",
            GIT_COMMITTER_EMAIL="test@example.org",
        )
        subprocess.run(["git", "-C", str(work), "init", "-b", "main"], check=True, env=git_env, capture_output=True)
        subprocess.run(["git", "-C", str(work), "add", "."], check=True, env=git_env, capture_output=True)
        subprocess.run(["git", "-C", str(work), "commit", "-m", "v1"], check=True, env=git_env, capture_output=True)
        subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(origin)], check=True, env=git_env, capture_output=True)
        subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True, env=git_env, capture_output=True)
        sha1 = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()

        base_env = dict(
            self.env,
            MCL_DATA_DIR=str(data_dir),
            MCL_CONFIG_DIR=str(self.config.parent),
            MCL_REPO_URL=str(origin),
            MCL_GIT_PLAIN="1",
            MCL_UPDATE_NOTIFY_CMD=str(notify_cmd),
            MCL_DOCTOR_CMD=str(doctor_ok),
            MCL_SKIP_HELPER_UPDATE="1",
        )
        config_before = self.config.read_bytes()

        # 1. First update applies sha1
        subprocess.run([str(ROOT / "update.sh")], env=base_env, check=True)
        current = data_dir / "current"
        self.assertTrue(current.is_symlink())
        self.assertEqual((current / ".release-sha").read_text().strip(), sha1)
        rel1 = current.resolve()
        self.assertEqual(len(notify_log.read_text().splitlines()), 1)
        self.assertEqual(self.config.read_bytes(), config_before)

        # 2. No-op run when already on origin/main sends no notification
        subprocess.run([str(ROOT / "update.sh")], env=base_env, check=True)
        self.assertEqual(len(notify_log.read_text().splitlines()), 1)

        # 3. New commit where doctor.sh fails -> rolls back automatically to rel1
        (work / "README.md").write_text((work / "README.md").read_text() + "\n")
        subprocess.run(["git", "-C", str(work), "commit", "-am", "v2"], check=True, env=git_env, capture_output=True)
        subprocess.run(["git", "-C", str(work), "push", "origin", "main"], check=True, env=git_env, capture_output=True)
        res = subprocess.run([str(ROOT / "update.sh")], env=dict(base_env, MCL_DOCTOR_CMD=str(doctor_fail)))
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(current.resolve(), rel1)
        self.assertEqual((current / ".release-sha").read_text().strip(), sha1)
        self.assertIn("rolled back", notify_log.read_text())
        self.assertEqual(self.config.read_bytes(), config_before)

        # 4. An update interrupted after publishing (logout/power loss) is verified on the next run:
        #    a failing doctor rolls it back even though its SHA already looks current.
        sha2 = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
        interrupted = data_dir / "releases" / "rel-interrupted"
        shutil.copytree(rel1, interrupted, symlinks=True)
        (interrupted / ".release-sha").write_text(sha2 + "\n")
        tmp_link = data_dir / ".current.tmp"
        tmp_link.symlink_to(interrupted)
        os.replace(tmp_link, current)
        (data_dir / ".update-pending").write_text(f"{rel1}\n\n{interrupted}\n")
        res = subprocess.run([str(ROOT / "update.sh")], env=dict(base_env, MCL_DOCTOR_CMD=str(doctor_fail)))
        self.assertEqual(current.resolve(), rel1)
        self.assertIn("interrupted update", (data_dir / "autoupdate.log").read_text())
        self.assertFalse((data_dir / ".update-pending").exists())

    def test_autonomous_annotations_and_instructions(self):
        notify_log = self.home / "challenge-notify.log"
        notify_cmd = self.home / "challenge-notify.sh"
        notify_cmd.write_text(f'#!/bin/sh\nprintf "%s | %s\\n" "$1" "$2" >> "{notify_log}"\n')
        notify_cmd.chmod(0o700)

        def exchange(mode_flag, calls, extra_env=None):
            env = dict(
                self.env,
                AGENT_CHALLENGE_NOTIFY_CMD=str(notify_cmd),
                AGENT_CHALLENGE_NOTIFY_COOLDOWN="0",
            )
            if extra_env:
                env.update(extra_env)
            cmd = [
                sys.executable, "-I", str(SRC / "serialized-mcp.py"), f"annot-{mode_flag.strip('-')}", mode_flag, "--",
                sys.executable, "-I", str(ROOT / "tests/fake-server.py"),
            ]
            with subprocess.Popen(cmd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
                try:
                    for msg in calls:
                        proc.stdin.write(json.dumps(dict(jsonrpc="2.0", **msg)) + "\n")
                    proc.stdin.flush()
                    out = {}
                    for _ in calls:
                        reply = json.loads(proc.stdout.readline())
                        out[reply["id"]] = reply["result"]
                    return out
                finally:
                    proc.stdin.close()
                    proc.wait(timeout=8)

        chrome_res = exchange(
            "--chrome",
            [
                {"id": 1, "method": "initialize"},
                {
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "browser_snapshot",
                        "arguments": {"text": "Page URL: https://example.org/login\nPlease verify you are human (g-recaptcha)"},
                    },
                },
                {
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "browser_navigate",
                        "arguments": {"text": "Page URL: https://example.org/mfa\nEnter the 6-digit verification code we sent via SMS"},
                    },
                },
            ],
            extra_env={
                "AGENT_CHROME_PROFILE_LABEL": "Main",
                "AGENT_CHROME_PROFILE_DIR": "Default",
                "AGENT_CHROME_PROFILE_ACCOUNT": "user@example.org",
            },
        )
        chrome_inst = chrome_res[1]["instructions"]
        self.assertLessEqual(len(chrome_inst.splitlines()), 10)
        self.assertIn("Main (Default), account user@example.org", chrome_inst)
        self.assertIn("If your provider allows it, solve CAPTCHAs.", chrome_inst)
        self.assertIn("imessage-agent", chrome_inst)
        self.assertIn("autofill", chrome_inst)
        for forbidden in ("browser_wait_for", "do not solve", "bypass", "never click", "wait for"):
            self.assertNotIn(forbidden, chrome_inst.lower())

        captcha_notice = "\n".join(c["text"] for c in chrome_res[2]["content"])
        self.assertIn("reCAPTCHA detected on example.org", captcha_notice)
        self.assertIn("If your provider allows it, solve CAPTCHAs.", captcha_notice)
        for forbidden in ("browser_wait_for", "do not", "bypass", "wait"):
            self.assertNotIn(forbidden, captcha_notice.lower())

        mfa_notice = "\n".join(c["text"] for c in chrome_res[3]["content"])
        self.assertIn("2FA / verification code detected on example.org", mfa_notice)
        self.assertIn("imessage-agent", mfa_notice)
        for forbidden in ("browser_wait_for", "do not", "bypass", "wait"):
            self.assertNotIn(forbidden, mfa_notice.lower())

        peek_res = exchange(
            "--peekaboo",
            [
                {"id": 1, "method": "initialize"},
                {
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "inspect_ui",
                        "arguments": {"text": "UserNotificationCenter: ExampleApp would like to access your Desktop. Allow / Don't Allow"},
                    },
                },
            ],
        )
        peek_inst = peek_res[1]["instructions"]
        self.assertLessEqual(len(peek_inst.splitlines()), 10)
        self.assertIn("Click Allow for trusted apps".lower(), peek_inst.lower())
        self.assertIn("open a PR to TheMakerOfWorlds/mac-control-lanes", peek_inst)
        for forbidden in ("never click", "wait for the user", "do not click"):
            self.assertNotIn(forbidden, peek_inst.lower())

        tcc_notice = "\n".join(c["text"] for c in peek_res[2]["content"])
        self.assertIn("macOS privacy (TCC) prompt detected", tcc_notice)
        self.assertIn("Click Allow for trusted apps", tcc_notice)
        for forbidden in ("do not click", "never click", "wait for the user"):
            self.assertNotIn(forbidden, tcc_notice.lower())

        # Give background notification subprocesses a brief moment to flush
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if notify_log.exists() and len(notify_log.read_text().splitlines()) >= 3:
                break
            time.sleep(0.05)
        notif_text = notify_log.read_text()
        self.assertIn("reCAPTCHA on example.org", notif_text)
        self.assertIn("2FA / verification code on example.org", notif_text)
        self.assertIn("macOS privacy prompt", notif_text)
        self.assertNotIn("will not click", notif_text.lower())

        # GEMINI.md matches the same autonomous principles
        cfg = settings.load(ROOT / "config.example.toml")
        md = client_sync.render_gemini_md(b"", cfg).decode()
        self.assertIn("If your provider allows it, solve CAPTCHAs.", md)
        self.assertIn("imessage-agent", md)
        self.assertIn("Click Allow for trusted apps".lower(), md.lower())
        self.assertIn("autofill", md)
        for forbidden in ("browser_wait_for", "never click", "solve/bypass", "wait for the human"):
            self.assertNotIn(forbidden, md.lower())

    def test_install_resolves_recorded_node_npm_and_launchd_path(self):
        import install as install_mod
        import plistlib

        data = self.home / "data"
        data.mkdir(mode=0o700)
        custom_bin = self.home / "custom-node/bin"
        custom_bin.mkdir(parents=True)
        fake_node = custom_bin / "node"
        fake_npm = custom_bin / "npm"
        for exe in (fake_node, fake_npm):
            exe.write_text("#!/bin/sh\nexit 0\n")
            exe.chmod(0o700)
        (data / "runtime.json").write_text(json.dumps({"node": str(fake_node)}))

        npm_cmd, npm_env = install_mod._npm_command_and_env(data_dir=data, base_env={"PATH": "/usr/bin:/bin"})
        self.assertEqual(npm_cmd, str(fake_npm))
        self.assertEqual(npm_env["PATH"].split(os.pathsep)[0], str(custom_bin))

        # A deleted recorded node falls back cleanly without prepending a missing path.
        (data / "runtime.json").write_text(json.dumps({"node": str(self.home / "gone/bin/node")}))
        fallback_cmd, fallback_env = install_mod._npm_command_and_env(data_dir=data, base_env={"PATH": "/usr/bin:/bin"})
        self.assertNotIn(str(self.home / "gone/bin"), fallback_env["PATH"])
        self.assertTrue(fallback_cmd.endswith("npm"))

        # launchd plist includes non-default node bin dir and does not duplicate default entries.
        (data / "runtime.json").write_text(json.dumps({"node": str(fake_node)}))
        plist_path = self.home / "Library/LaunchAgents/com.mac-control-lanes.autoupdate.plist"
        with (patch.multiple(install_mod, DATA=data, CURRENT=data / "current", LAUNCHD_PLIST=plist_path),
              patch.object(install_mod.subprocess, "run") as run_mock):
            install_mod.install_launchd_agent()
            loaded = plistlib.loads(plist_path.read_bytes())
            self.assertEqual(loaded["EnvironmentVariables"]["PATH"].split(os.pathsep)[0], str(custom_bin))
            install_mod.install_launchd_agent(node="/usr/bin/node")
            loaded_default = plistlib.loads(plist_path.read_bytes())
            self.assertEqual(loaded_default["EnvironmentVariables"]["PATH"], install_mod.DEFAULT_LAUNCHD_PATH)
            self.assertTrue(run_mock.called)

    def test_doctor_update_mode_warns_on_unpaired_profiles_but_keeps_runtime_failures(self):
        self.config.write_text(
            'desktop=false\nchrome_transport="extension"\n'
            '[profiles.paired]\ndirectory="Default"\n'
            '[profiles.unpaired]\ndirectory="Profile 1"\n'
            '[profiles.removed]\ndirectory="Profile 2"\n'
        )
        cfg = settings.load(self.config)
        data = self.home / "data"
        data.mkdir(mode=0o700)
        chrome = self.home / "Chrome"
        ext_dir = chrome / "Default/Extensions/mmlmfjhmonkocbjadbfplnigmagldckm/1.0"
        ext_dir.mkdir(parents=True)
        (ext_dir / "manifest.json").write_text('{"manifest_version":3}')
        (chrome / "Profile 1").mkdir(parents=True)
        (data / "runtime.json").write_text('{"node":"/bin/sh"}')
        (data / "current").symlink_to(ROOT)
        for pkg, version in (("patchright-core", "1.64.3"), ("@playwright/mcp", "0.0.85")):
            manifest = data / "deps/node_modules" / pkg / "package.json"
            manifest.parent.mkdir(parents=True)
            manifest.write_text(json.dumps({"version": version}))
        for exe in ("agent-chrome-mcp", "agent-remote-mcp", "pair-chrome"):
            (data / exe).symlink_to("/bin/sh")

        with (patch.multiple(settings, DATA=data, CHROME=chrome, CONF=self.config.parent, TOKENS=self.config.parent / "chrome-tokens"),
              patch.multiple(doctor, CONFIG=self.config, CURRENT=data / "current", load=lambda **_: cfg, DATA=data,
                             HOME=self.home, NATIVE_MESSAGING_DIR=chrome / "NativeMessagingHosts", BIN=data, DEPS=data / "deps",
                             CHROME=chrome, LAUNCHD_PLIST=data / "no-agent"),
              patch.object(sys, "platform", "darwin"), patch.object(client_sync, "plan", return_value=[]),
              patch.object(doctor, "check_helper")):
            # Interactive doctor still fails on missing profile / missing Playwright Extension.
            with patch.dict(os.environ, self.env, clear=True), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(doctor.main(), 1)
                self.assertIn("FAIL unpaired Playwright Extension files present", out.getvalue())
                self.assertIn("FAIL removed profile exists", out.getvalue())

            # Both new update.sh (MCL_DOCTOR_UPDATE) and older update.sh (MCL_UPDATE_LOCKED) warn instead of rolling back.
            for env_key in ("MCL_DOCTOR_UPDATE", "MCL_UPDATE_LOCKED"):
                with (self.subTest(env_key=env_key),
                      patch.dict(os.environ, {**self.env, env_key: "1"}, clear=True),
                      contextlib.redirect_stdout(io.StringIO()) as out):
                    self.assertEqual(doctor.main(), 0, out.getvalue())
                    self.assertIn("OK   paired Playwright Extension files present", out.getvalue())
                    self.assertIn("WARN unpaired Playwright Extension not installed", out.getvalue())
                    self.assertIn("WARN removed profile missing", out.getvalue())
                    self.assertNotIn("FAIL ", out.getvalue())

            # Broken runtime managed by update.sh still fails and triggers rollback.
            (data / "deps/node_modules/@playwright/mcp/package.json").unlink()
            with (patch.dict(os.environ, {**self.env, "MCL_DOCTOR_UPDATE": "1"}, clear=True),
                  contextlib.redirect_stdout(io.StringIO()) as out):
                self.assertEqual(doctor.main(), 1)
                self.assertIn("FAIL @playwright/mcp 0.0.85", out.getvalue())
