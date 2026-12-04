"""Read-only checks; never start Chrome, connect to its WebSocket or read pairing tokens."""
import http.client
import json
import os
import re
import socket
import stat
import subprocess
import sys
from pathlib import Path

import client_sync
import helper_client
from settings import (
    BIN,
    CHROME,
    CONFIG,
    CURRENT,
    DATA,
    DEPS,
    HELPER_APP,
    HELPER_LAUNCHD_LABEL,
    HELPER_LAUNCHD_PLIST,
    HELPER_SOCKET,
    HOME,
    LAUNCHD_PLIST,
    NATIVE_MESSAGING_DIR,
    PEEK_VERSION,
    TAB_GROUP_EXT_DIR,
    TAB_GROUP_EXT_ID,
    TAB_GROUP_HOST_NAME,
    chrome_transport,
    lanes,
    load,
    peekaboo_bridge_running,
    resolved_paths,
    worker_paths,
)


def _extension_present(ext_root):
    """True/False when the extension folder can be read; None when macOS privacy blocks reading it."""
    try:
        entries = os.listdir(ext_root)
        return any((ext_root / name / "manifest.json").is_file() for name in entries)
    except FileNotFoundError:
        return False
    except PermissionError:
        return None


def _tab_group_extension_present(profile):
    present = _extension_present(profile / "Extensions" / TAB_GROUP_EXT_ID)
    if present is not False:
        return present
    for name in ("Secure Preferences", "Preferences"):
        try:
            with (profile / name).open("rb") as stream:
                prefs = json.load(stream)
            if TAB_GROUP_EXT_ID in prefs.get("extensions", {}).get("settings", {}):
                return True
        except FileNotFoundError:
            continue
        except (OSError, ValueError, AttributeError, TypeError):
            return None
    return False


def is_helper_agent_loaded(runner=subprocess.run):
    if sys.platform != "darwin":
        return True
    try:
        res = runner(
            ["/bin/launchctl", "print", f"gui/{os.getuid()}/{HELPER_LAUNCHD_LABEL}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=False,
        )
        return getattr(res, "returncode", 1) == 0
    except Exception:
        return False


def check_helper(
    *,
    helper_app=None,
    helper_socket=None,
    helper_plist=None,
    status_fn=None,
    agent_loaded_fn=None,
):
    app = helper_app if helper_app is not None else HELPER_APP
    sock = helper_socket if helper_socket is not None else HELPER_SOCKET
    plist = helper_plist if helper_plist is not None else HELPER_LAUNCHD_PLIST
    if not (app.is_dir() and (app / "Contents/MacOS/LanesHelper").is_file()):
        print("WARN Lanes Helper not installed (run ./install.sh to build for Electron background control)")
        return
    loaded = (agent_loaded_fn or is_helper_agent_loaded)()
    if not loaded:
        print(f"WARN Lanes Helper LaunchAgent not loaded (run: launchctl bootstrap gui/{os.getuid()} {plist})")
    st = (status_fn or (lambda: helper_client.status(sock)))()
    if not (st and st.get("ok")):
        print(f"WARN Lanes Helper installed ({app}) but socket refused connections or is not active ({sock})")
        return
    trusted = st.get("trusted") in (True, 1)
    if trusted:
        print(f"OK   Lanes Helper running (Accessibility granted, {sock})")
    else:
        print(
            f"WARN Lanes Helper running (Accessibility not granted, trusted={st.get('trusted')!r} — "
            f"enable {app.name} in System Settings -> Privacy & Security -> Accessibility)"
        )


def check_native_app(paths, ready_fn=None):
    """Report the Mac Control Lanes app without starting it; the desktop lane falls back to Peekaboo meanwhile."""
    if ready_fn is None:
        import launch
        ready_fn = launch.native_desktop_ready
    ctl, reason = ready_fn(paths, start=False)
    if ctl:
        print("OK   Mac Control Lanes app ready (native desktop lane)")
        return True
    print(f"WARN Mac Control Lanes app {reason}; the desktop lane uses Peekaboo until it is ready")
    return False


def broker_approval(state_path, chrome):
    try:
        fd = os.open(state_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                    or info.st_size > 8192):
                return None
            state = json.loads(stream.read(8193))
        port, pid, token = state["port"], state["pid"], state["token"]
        if (type(port) is not int or not 0 < port < 65536 or type(pid) is not int or pid <= 0
                or not isinstance(token, str) or len(token) < 16 or Path(state["userDataDir"]).resolve() != chrome.resolve()):
            return None
        os.kill(pid, 0)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.4)
        try:
            conn.request("GET", "/health", headers={"Authorization": "Bearer " + token})
            response = conn.getresponse()
            if response.status != 200:
                return None
            health = json.loads(response.read(8193))
        finally:
            conn.close()
        if health["ok"] is True and health["pid"] == pid and health["userDataDir"] == state["userDataDir"]:
            if health.get("connected") is True:
                return "connected"
            if health.get("approvalState") in ("pending", "rejected"):
                return health["approvalState"]
    except (OSError, ValueError, TypeError, KeyError, OverflowError, http.client.HTTPException):
        pass
    return None


def check_remote_debugging(chrome, state_path):
    approval = broker_approval(state_path, chrome)
    if approval:
        print({"connected": "OK   CDP broker connected", "pending": "INFO CDP broker approval pending",
               "rejected": "WARN CDP broker approval rejected"}[approval])
        return approval
    try:
        fd = os.open(chrome / "DevToolsActivePort", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            raw = stream.read(4097) if stat.S_ISREG(os.fstat(fd).st_mode) else b""
        lines = raw.splitlines()
        if (len(raw) > 4096 or len(lines) != 2 or not re.fullmatch(rb"[0-9]{1,5}", lines[0]) or not 0 < int(lines[0]) < 65536
                or not re.fullmatch(rb"/devtools/browser(?:/[a-zA-Z0-9-]+)?", lines[1])):
            print("WARN Chrome DevToolsActivePort malformed")
            return "malformed"
    except FileNotFoundError:
        print("INFO Chrome DevToolsActivePort absent (remote debugging not advertised)")
        return "absent"
    except OSError:
        print("WARN Chrome DevToolsActivePort unreadable")
        return "unreadable"
    try:
        with socket.create_connection(("127.0.0.1", int(lines[0])), timeout=0.4):
            print("INFO Chrome loopback listener present (approval unverified)")
            return "listening"
    except OSError:
        print("WARN Chrome DevToolsActivePort port not listening on loopback")
        return "not_listening"


def main(update_mode=None):
    if update_mode is None:
        update_mode = bool(os.environ.get("MCL_DOCTOR_UPDATE") or os.environ.get("MCL_UPDATE_LOCKED"))
    failures = []

    def check(ok, description):
        print(("OK   " if ok else "FAIL ") + description)
        if not ok:
            failures.append(description)

    cfg = load() if CONFIG.is_file() else {}
    paths = resolved_paths(cfg)
    check(sys.platform == "darwin", "macOS host")
    desktop = cfg.get("desktop", True)
    if desktop:
        check(
            os.access(paths["peekaboo_cli"], os.X_OK) and (paths["peekaboo_app"] / "Contents/Info.plist").exists(),
            f"Pinned Peekaboo {PEEK_VERSION} CLI and bridge app",
        )
        if peekaboo_bridge_running(paths["peekaboo_app"]):
            print("OK   Peekaboo bridge app running")
        else:
            # The CLI falls back to Peekaboo's on-demand daemon, so this degrades rather than breaks.
            print(
                "WARN Peekaboo bridge app not running (stale or missing bridge.sock); Peekaboo falls back to its "
                f"on-demand daemon. Restore with: open -g -a \"{paths['peekaboo_app']}\""
            )
    else:
        print("INFO Peekaboo skipped (browser-only mode)")
    for entry, version in (("patchright-core", "1.64.3"), ("@playwright/mcp", "0.0.85")):
        manifest = DEPS / "node_modules" / entry / "package.json"
        check(manifest.exists() and json.loads(manifest.read_text())["version"] == version, f"{entry} {version}")
    runtime = DATA / "runtime.json"
    check(runtime.is_file() and os.access(json.loads(runtime.read_text())["node"], os.X_OK), "Recorded Node executable")
    check(
        CURRENT.is_symlink() and (CURRENT / "src/serialized-mcp.py").is_file() and (CURRENT / "src/launch.py").is_file(),
        "Active release symlink (current)",
    )
    for exe in ("agent-chrome-mcp", "agent-remote-mcp", "pair-chrome") + (("agent-desktop-mcp",) if desktop else ()):
        check(os.access(BIN / exe, os.X_OK), exe)
    if os.access(BIN / "bootstrap-chrome", os.X_OK):
        print("OK   bootstrap-chrome")
    else:
        print("INFO bootstrap-chrome not installed (run ./install.sh to add)")
    check(CONFIG.is_file(), "User configuration")
    transport = chrome_transport(cfg)
    if transport != "extension":
        host = NATIVE_MESSAGING_DIR / f"{TAB_GROUP_HOST_NAME}.json"
        try:
            host_installed = stat.S_ISREG(host.stat().st_mode) and os.access(BIN / "agent-tab-group-host", os.X_OK)
        except FileNotFoundError:
            host_installed = False
        except PermissionError:
            host_installed = None
        if host_installed is True:
            print("OK   Optional Tab Groups native host installed")
        elif host_installed is None:
            print("INFO Optional Tab Groups native host not checked (Chrome data unavailable)")
        else:
            print("INFO Optional Tab Groups native host not verified; run ./install.sh to install")
    cdp_state = None
    if cfg.get("profiles") and transport != "extension":
        state_path = os.environ.get("AGENT_CDP_BROKER_STATE") or CONFIG.parent / "cdp-broker.json"
        cdp_state = check_remote_debugging(CHROME, state_path)
    if CONFIG.is_file():
        for key, row in cfg.get("profiles", {}).items():
            profile = CHROME / row["directory"]
            try:
                if stat.S_ISDIR(profile.stat().st_mode):
                    check(True, f"{key} profile exists")
                elif update_mode:
                    print(f"WARN {key} profile missing (skipped during auto-update)")
                else:
                    check(False, f"{key} profile exists")
            except FileNotFoundError:
                if update_mode:
                    print(f"WARN {key} profile missing (skipped during auto-update)")
                else:
                    check(False, f"{key} profile exists")
            except PermissionError:
                print(f"INFO {key} profile not checked (macOS blocks this process from Chrome data)")
            if transport != "extension":
                installed = _tab_group_extension_present(profile)
                if installed is True:
                    print(f"INFO {key} Tab Groups companion {TAB_GROUP_EXT_ID} installed")
                elif installed is None:
                    print(f"INFO {key} Tab Groups companion not checked (Chrome data unavailable)")
                else:
                    print(f"INFO {key} optional colored Tab Groups: Load unpacked {TAB_GROUP_EXT_DIR} in chrome://extensions")
            if transport == "cdp":
                print(f"INFO {key} Playwright Extension not required (chrome_transport=cdp)")
                continue
            extensions = profile / "Extensions" / "mmlmfjhmonkocbjadbfplnigmagldckm"
            present = _extension_present(extensions)
            if present is None:
                # Background jobs (e.g. the launchd updater) can be denied Chrome's data by macOS privacy.
                print(f"INFO {key} Playwright Extension not checked (macOS blocks this process from Chrome data)")
            elif not present and cdp_state in ("connected", "listening", "pending"):
                print(f"INFO {key} Playwright Extension absent (CDP {cdp_state})")
            elif not present and update_mode:
                # Auto-updates never install Chrome extensions; rolling back cannot add them.
                print(f"WARN {key} Playwright Extension not installed (run ./install.sh to bootstrap)")
            else:
                check(present, f"{key} Playwright Extension files present")
            path = paths["tokens_dir"] / row["directory"]
            if path.exists() or path.is_symlink():
                info = path.lstat()
                check(
                    stat.S_ISREG(info.st_mode)
                    and stat.S_IMODE(info.st_mode) == 0o600
                    and info.st_uid == os.getuid()
                    and info.st_size > 0,
                    f"{key} pairing-file ownership and mode",
                )
            else:
                print(f"INFO {key} uses manual approval until paired")
        for key, worker in cfg.get("workers", {}).items():
            try:
                worker_paths(cfg, key)
                check(True, f"{key} isolated headless worker ({worker.get('viewport', '1440x900')})")
            except (ValueError, OSError) as error:
                check(False, str(error))
        changes = client_sync.plan(cfg, lanes(cfg))
        for path, old, new in changes:
            if path.name == "GEMINI.md" and old != new:
                print(f"INFO Instructions in {path} differ (run ./install.sh to refresh)")
            else:
                check(old == new, f"Registered servers in {path}")
        if not changes:
            print("INFO no clients detected")
        for key in cfg.get("remotes", {}):
            print(f"INFO SSH lane {key} configured (no connection attempted)")
    if desktop:
        check_helper()
        if cfg.get("desktop_engine", "peekaboo") == "native":
            check_native_app(paths)
    else:
        print("INFO Lanes Helper skipped (browser-only mode)")
    if LAUNCHD_PLIST.is_file():
        print(f"OK   Auto-update launchd agent installed ({LAUNCHD_PLIST})")
    else:
        print("INFO Auto-update launchd agent not installed")
    return int(bool(failures))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, KeyError, ValueError, TypeError) as error:
        raise SystemExit(str(error))
