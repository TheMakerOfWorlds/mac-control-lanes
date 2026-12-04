"""Provision checked releases and merge user-scope MCP registrations (Peekaboo-first)."""
import argparse
import filecmp
import fcntl
import hashlib
import importlib.util
import json
import os
import platform
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
import time
from pathlib import Path

import client_sync
import doctor
import helper_client
from settings import (
    APP,
    BIN,
    CONFIG,
    CURRENT,
    DATA,
    DEFAULT_REPO,
    DEPS,
    HELPER_APP,
    HELPER_LAUNCHD_LABEL,
    HELPER_LAUNCHD_PLIST,
    HELPER_SOCKET,
    HOME,
    LAUNCHD_LABEL,
    LAUNCHD_PLIST,
    NATIVE_MESSAGING_DIR,
    PEEK,
    PEEK_VERSION,
    RELEASES,
    TAB_GROUP_EXT_DIR,
    TAB_GROUP_EXT_ID,
    TAB_GROUP_HOST_NAME,
    atomic_write,
    chrome_transport,
    lanes,
    load,
    resolved_paths,
    peekaboo_bridge_running,
)

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "config.example.toml"
ASSETS = {
    "peekaboo-macos-universal.tar.gz": "8144e52690aa133f5337a328fa558691bd4d2203f41bf57a11b5896f592a0737",
    f"Peekaboo-{PEEK_VERSION}.app.zip": "b64078157022720b31d20437a00f699a8082e8932cae65f1b75a2ae06f246f6c",
}
RELEASE_ITEMS = (
    "src",
    "extension",
    "deps",
    "helper",
    "tests",
    "config.example.toml",
    "install.sh",
    "doctor.sh",
    "update.sh",
    "python.sh",
)
ACCESSIBILITY_PANE = "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
SCREEN_RECORDING_PANE = "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"


def _load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parent / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def install_peekaboo(stage, paths):
    if paths["peekaboo_cli"].is_file() and (paths["peekaboo_app"] / "Contents/Info.plist").is_file():
        return
    if (PEEK / "peekaboo").is_file() and (APP / "Contents/Info.plist").is_file():
        return
    if PEEK.exists():
        raise ValueError(f"Incomplete Peekaboo directory: {PEEK}. Move it aside and rerun")
    for name, digest in ASSETS.items():
        dest = stage / name
        subprocess.run(
            [
                "curl", "--fail", "--location", "--silent", "--show-error", "--retry", "2",
                "--proto", "=https", "--output", str(dest),
                f"https://github.com/openclaw/Peekaboo/releases/download/v{PEEK_VERSION}/{name}",
            ],
            check=True,
        )
        with dest.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"SHA-256 mismatch for {name}")
    cli = stage / "peekaboo-macos-universal"
    subprocess.run(["/usr/bin/tar", "-xzf", str(stage / "peekaboo-macos-universal.tar.gz"), "-C", str(stage)], check=True)
    subprocess.run(["/usr/bin/ditto", "-x", "-k", str(stage / f"Peekaboo-{PEEK_VERSION}.app.zip"), str(cli)], check=True)
    if not (cli / "peekaboo").is_file() or not (cli / "Peekaboo.app/Contents/Info.plist").is_file():
        raise ValueError("Unexpected Peekaboo release layout")
    cli.rename(PEEK)


def open_peekaboo_app(paths, runner=subprocess.run, sleep_fn=time.sleep):
    """Open Peekaboo in the background (`open -g`) and wait briefly for its bridge socket."""
    keep_peekaboo_running(paths, runner=runner)
    socket = HOME / "Library/Application Support/Peekaboo/bridge.sock"
    if not peekaboo_bridge_running(paths["peekaboo_app"], socket):  # missing, or stale with no listener
        runner(["/usr/bin/open", "-g", "-a", str(paths["peekaboo_app"])], check=True)
        deadline = time.monotonic() + 8.0
        while not peekaboo_bridge_running(paths["peekaboo_app"], socket) and time.monotonic() < deadline:
            sleep_fn(0.25)
    return socket


def keep_peekaboo_running(paths, runner=subprocess.run):
    """Opt Peekaboo out of AppKit Automatic Termination.

    Started in the background with no windows, macOS otherwise quits the bridge app within
    seconds, and the desktop lanes lose the bridge that holds Screen Recording.
    """
    if sys.platform != "darwin" or not (paths["peekaboo_app"] / "Contents/Info.plist").exists():
        return
    try:
        bundle = plistlib.loads((paths["peekaboo_app"] / "Contents/Info.plist").read_bytes()).get("CFBundleIdentifier")
    except Exception:
        return
    if bundle:
        runner(["/usr/bin/defaults", "write", bundle, "NSDisableAutomaticTermination", "-bool", "YES"],
               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def check_peekaboo_permissions(paths, runner=subprocess.run):
    """Return (accessibility_ok, screen_recording_ok) from `peekaboo permissions status --json`."""
    socket = HOME / "Library/Application Support/Peekaboo/bridge.sock"
    cmd = [str(paths["peekaboo_cli"]), "permissions", "status", "--json"]
    if peekaboo_bridge_running(paths["peekaboo_app"], socket):
        cmd.extend(["--bridge-socket", str(socket)])
    res = runner(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0 or not res.stdout.strip():
        return (False, False)
    try:
        payload = json.loads(res.stdout)
    except json.JSONDecodeError:
        return (False, False)
    perms = payload.get("data", {}).get("permissions", [])
    by_name = {p.get("name", "").lower(): bool(p.get("isGranted")) for p in perms if isinstance(p, dict)}
    return (by_name.get("accessibility", False), by_name.get("screen recording", False))


def ensure_peekaboo_permissions(paths, runner=subprocess.run, sleep_fn=time.sleep, poll_interval=2.0, wait=True):
    """Open Peekaboo, deep-link missing Privacy panes, and optionally poll until granted."""
    open_peekaboo_app(paths, runner=runner, sleep_fn=sleep_fn)
    acc_ok, scr_ok = check_peekaboo_permissions(paths, runner=runner)
    if acc_ok and scr_ok:
        print("OK   Peekaboo permissions granted (Accessibility, Screen Recording)")
        return True
    missing = []
    if not acc_ok:
        missing.append("Accessibility")
        runner(["/usr/bin/open", ACCESSIBILITY_PANE], check=False)
    if not scr_ok:
        missing.append("Screen Recording")
        runner(["/usr/bin/open", SCREEN_RECORDING_PANE], check=False)
    if not wait:
        print(
            f"WAIT Grant Peekaboo {', '.join(missing)} in System Settings "
            "(Privacy & Security -> Accessibility / Screen & System Audio Recording).",
            flush=True,
        )
        return False
    print(
        "Grant Peekaboo Accessibility and Screen Recording in System Settings "
        "(waiting until granted; press Ctrl-C to stop)...",
        flush=True,
    )
    while not (acc_ok and scr_ok):
        sleep_fn(poll_interval)
        acc_ok, scr_ok = check_peekaboo_permissions(paths, runner=runner)
    print("OK   Peekaboo permissions granted (Accessibility, Screen Recording)")
    return True


DEFAULT_LAUNCHD_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def _recorded_node(data_dir=None):
    runtime = (Path(data_dir) if data_dir is not None else DATA) / "runtime.json"
    if not runtime.is_file():
        return None
    try:
        node = json.loads(runtime.read_text(encoding="utf-8")).get("node")
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    return str(node) if isinstance(node, str) and node else None


def _npm_command_and_env(node=None, *, data_dir=None, base_env=None):
    """Resolve npm and PATH so launchd updates find non-default Node installs (nvm, ~/.local, etc.)."""
    env = dict(os.environ if base_env is None else base_env)
    recorded = node or _recorded_node(data_dir)
    if recorded and os.access(recorded, os.X_OK):
        node_dir = Path(recorded).parent
        sibling = node_dir / "npm"
        if sibling.is_file() and os.access(sibling, os.X_OK):
            dir_str = str(node_dir)
            parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
            if dir_str not in parts:
                env["PATH"] = os.pathsep.join([dir_str, *parts]) if parts else dir_str
            return str(sibling), env
    npm = shutil.which("npm", path=env.get("PATH"))
    return npm or "npm", env


def install_engines(stage, node=None):
    lock = ROOT / "deps/package-lock.json"
    patch = ROOT / "src/ensure-patchright-background.py"
    version = hashlib.sha256(lock.read_bytes() + patch.read_bytes()).hexdigest()[:16]
    dest = DATA / ("engines-" + version)
    bundle_path = Path("node_modules/patchright-core/lib/coreBundle.js")
    if not (dest / bundle_path).is_file():  # missing, or damaged (files deleted): build it again
        work = stage / "engines"
        shutil.copytree(ROOT / "deps", work)
        npm, npm_env = _npm_command_and_env(node)
        subprocess.run([npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund"], cwd=work, env=npm_env, check=True)
        subprocess.run([sys.executable, "-I", str(patch), str(work / bundle_path)], check=True)
        if dest.is_symlink():
            raise ValueError(f"Refusing symlinked engines directory: {dest}")
        damaged = stage / "engines-damaged"
        if dest.exists():
            dest.rename(damaged)
        work.rename(dest)
        shutil.rmtree(damaged, ignore_errors=True)
    else:
        bundle = stage / "coreBundle.js"
        shutil.copy2(dest / bundle_path, bundle)
        subprocess.run([sys.executable, "-I", str(patch), str(bundle)], check=True)
        if not filecmp.cmp(bundle, dest / bundle_path, shallow=False):
            os.replace(bundle, dest / bundle_path)
    if DEPS.is_symlink() and DEPS.resolve() == dest:
        return
    previous = DEPS.resolve() if DEPS.is_symlink() else None
    link = stage / "engine-link"
    link.symlink_to(dest)
    os.replace(link, DEPS)
    # Keep the new engine and the one it replaced (rollback); drop older ones (~30 MB each).
    for old in DATA.glob("engines-*"):
        if old.is_dir() and old.resolve() not in (dest.resolve(), previous):
            shutil.rmtree(old, ignore_errors=True)


def stage_release(stage):
    RELEASES.mkdir(mode=0o700, parents=True, exist_ok=True)
    release_id = f"rel-{time.strftime('%Y%m%d%H%M%S')}-{os.getpid()}"
    work = stage / release_id
    work.mkdir(mode=0o700)
    for item in RELEASE_ITEMS:
        src = ROOT / item
        if not src.exists():
            continue
        dst = work / item
        if src.is_dir():
            shutil.copytree(
                src,
                dst,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"),
            )
        else:
            shutil.copy2(src, dst)
    sha_file = ROOT / ".release-sha"
    if sha_file.is_file():
        shutil.copy2(sha_file, work / ".release-sha")
    elif (ROOT / ".git").exists():
        res = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            (work / ".release-sha").write_text(res.stdout.strip() + "\n")
    dest = RELEASES / release_id
    work.rename(dest)
    link = stage / "current-link"
    link.symlink_to(dest)
    os.replace(link, CURRENT)
    # Keep current, the previous release, and anything younger than 7 days: running agent sessions
    # keep loading files from the release they started with.
    existing = sorted(
        (p for p in RELEASES.iterdir() if p.is_dir()),
        key=lambda p: p.stat().st_mtime_ns,
        reverse=True,
    )
    cutoff = time.time() - 7 * 86400
    for old in existing[2:]:
        if old.resolve() != dest.resolve() and old.stat().st_mtime < cutoff:
            shutil.rmtree(old, ignore_errors=True)
    return dest


def write_runtime(node, repo):
    commands = {
        "agent-desktop-mcp": ("launch.py", "desktop"),
        "agent-chrome-mcp": ("launch.py", "chrome"),
        "agent-tab-group-host": ("launch.py", "tab-group-host"),
        "agent-remote-mcp": ("launch.py", "remote"),
        "pair-chrome": ("save-chrome-token.py",),
        "bootstrap-chrome": ("bootstrap-chrome.py",),
    }
    for name, (script, *args) in commands.items():
        argv = [sys.executable, "-E", "-s", "-B", str(CURRENT / "src" / script), *args]
        env = ""
        if name == "agent-tab-group-host":
            env = f"MCL_DATA_DIR={shlex.quote(str(DATA))} MCL_CONFIG_DIR={shlex.quote(str(CONFIG.parent))} "
        wrapper = ("#!/bin/sh\n" + env + "exec " + shlex.join(argv) + ' "$@"\n').encode()
        path = BIN / name
        if not path.exists() or path.read_bytes() != wrapper or not os.access(path, os.X_OK):
            atomic_write(path, wrapper, 0o700)
    path = DATA / "runtime.json"
    content = json.dumps({"node": node, "python": sys.executable, "repo": repo}, indent=2).encode()
    if not path.exists() or path.read_bytes() != content:
        atomic_write(path, content)


def _replace_tree(staged, dest):
    previous = staged.with_name(staged.name + ".previous")
    if dest.is_symlink():
        raise ValueError(f"Refusing symlinked installation directory: {dest}")
    if dest.exists():
        dest.rename(previous)
    try:
        staged.rename(dest)
    except OSError:
        if previous.exists():
            previous.rename(dest)
        raise


def install_tab_group_extension_and_host(cfg=None):
    """Optional companion for the opt-in CDP transport; nothing is written for the default extension transport."""
    if chrome_transport(load(CONFIG) if cfg is None and CONFIG.is_file() else (cfg or {})) == "extension":
        return
    source = ROOT / "extension/tab-groups"
    if not (source / "manifest.json").is_file():
        return
    TAB_GROUP_EXT_DIR.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    if TAB_GROUP_EXT_DIR.is_symlink():
        raise ValueError(f"Refusing symlinked extension directory: {TAB_GROUP_EXT_DIR}")
    def files(root):
        return {path.relative_to(root) for path in root.rglob("*") if path.is_file() and path.name != ".DS_Store"}

    expected = files(source)
    if (not TAB_GROUP_EXT_DIR.is_dir() or expected != files(TAB_GROUP_EXT_DIR) or
            any((TAB_GROUP_EXT_DIR / name).is_symlink() or not filecmp.cmp(source / name, TAB_GROUP_EXT_DIR / name, shallow=False)
                for name in expected)):
        with tempfile.TemporaryDirectory(dir=TAB_GROUP_EXT_DIR.parent) as temp:
            staged = Path(temp) / "new"
            shutil.copytree(source, staged, ignore=shutil.ignore_patterns(".DS_Store"))
            _replace_tree(staged, TAB_GROUP_EXT_DIR)
    path = NATIVE_MESSAGING_DIR / f"{TAB_GROUP_HOST_NAME}.json"
    manifest = {"name": TAB_GROUP_HOST_NAME, "description": "Mac Control Lanes native CDP tab-group bridge",
                "path": str(BIN / "agent-tab-group-host"), "type": "stdio",
                "allowed_origins": [f"chrome-extension://{TAB_GROUP_EXT_ID}/"]}
    content = (json.dumps(manifest, indent=2) + "\n").encode()
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o777 != 0o644 or path.read_bytes() != content:
        atomic_write(path, content, 0o644)


HELPER_SOURCE_FILES = (
    "AppIcon.icns",
    "Info.plist",
    "LanesHelper.m",
    "LanesHelper.swift",
    "build.sh",
)


NATIVE_SOURCE_ITEMS = ("Package.swift", "build.sh", "Sources", "packaging", "plugin", "scripts/v2/bundle.py")


def native_source_hash(root=None):
    """Deterministic SHA-256 over everything build.sh compiles into MacControlLanes.app."""
    base = Path(root) if root is not None else ROOT
    h = hashlib.sha256()
    for item in NATIVE_SOURCE_ITEMS:
        path = base / item
        files = sorted(p for p in path.rglob("*") if p.is_file()) if path.is_dir() else ([path] if path.is_file() else [])
        for file in files:
            if file.name == ".DS_Store":
                continue
            h.update(str(file.relative_to(base)).encode("utf-8"))
            h.update(b"\0")
            h.update(file.read_bytes())
            h.update(b"\0")
    return h.hexdigest()


NATIVE_MIN_SWIFT = (6, 1)  # oldest toolchain verified to build the app (Command Line Tools / Xcode 16.3+)


def _swift_version(runner=subprocess.run):
    try:
        out = runner(["/usr/bin/xcrun", "swift", "--version"], capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"Swift version (\d+)\.(\d+)", (out.stdout or "") + (out.stderr or ""))
    return (int(match.group(1)), int(match.group(2))) if match else None


def _developer_id_identity(runner=subprocess.run):
    try:
        out = runner(["/usr/bin/security", "find-identity", "-v", "-p", "codesigning"],
                     capture_output=True, text=True, timeout=10, check=False).stdout or ""
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r'"(Developer ID Application: [^"]+)"', out)
    return match.group(1) if match else None


def install_native_app(cfg=None, *, runner=subprocess.run, root=None, app_path=None, data_dir=None, build_root=None):
    """Build and install MacControlLanes.app when the desktop lane uses the native engine.

    Only rebuilds when its sources change, signs with the Mac's Developer ID identity so privacy grants
    persist, and keeps the installed app on any failure (the desktop lane then falls back to Peekaboo).
    Builds in the system temporary folder: build.sh refuses output inside the installed state."""
    cfg = cfg if cfg is not None else (load(CONFIG) if CONFIG.is_file() else {})
    if not cfg.get("desktop", True) or cfg.get("desktop_engine", "peekaboo") != "native":
        return {"installed": False, "skipped": "desktop_engine is not native"}
    root = Path(root) if root is not None else ROOT
    app = Path(app_path) if app_path is not None else resolved_paths(cfg)["native_app"]
    data = Path(data_dir) if data_dir is not None else DATA
    if not (root / "Package.swift").is_file() or not (root / "build.sh").is_file():
        return {"installed": app.is_dir(), "skipped": "no native sources in this release"}
    stamp = data / ".native-app-source-sha256"
    current = native_source_hash(root)
    if app.is_dir() and stamp.is_file() and stamp.read_text(encoding="utf-8").strip() == current:
        return {"installed": True, "rebuilt": False}
    swift = _swift_version(runner)
    if swift is None or swift < NATIVE_MIN_SWIFT:
        return {"installed": app.is_dir(), "skipped": "needs Swift 6.1 or newer (Command Line Tools or Xcode 16.3+)"}
    identity = _developer_id_identity(runner)
    if not identity:
        return {"installed": app.is_dir(), "skipped": "needs a Developer ID Application signing identity"}
    commit = (root / ".release-sha").read_text(encoding="utf-8").strip() if (root / ".release-sha").is_file() else ""
    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix="mcl-native-build-", dir=build_root))
    try:
        env = dict(os.environ, SIGNING_IDENTITY=identity)
        if re.fullmatch(r"[0-9a-f]{40}", commit):
            env["MCL_BUILD_COMMIT"] = commit
        res = runner(["/bin/bash", str(root / "build.sh"), "release", str(out)], cwd=str(root), env=env,
                     capture_output=True, text=True, timeout=3600, check=False)
        built = out / "MacControlLanes.app"
        if res.returncode != 0 or not built.is_dir():
            tail = ((res.stderr or "") + (res.stdout or "")).strip().splitlines()[-3:]
            return {"installed": app.is_dir(), "error": "build failed: " + " | ".join(tail)}
        app.parent.mkdir(parents=True, exist_ok=True)
        staged = app.with_name(app.name + ".new")
        shutil.rmtree(staged, ignore_errors=True)
        runner(["/usr/bin/ditto", str(built), str(staged)], check=True, capture_output=True, timeout=600)
        was_running = runner(["/usr/bin/pgrep", "-f", str(app / "Contents/MacOS/")], capture_output=True,
                             check=False).returncode == 0
        if was_running:
            runner(["/usr/bin/pkill", "-TERM", "-f", str(app / "Contents/MacOS/")], capture_output=True, check=False)
        previous = app.with_name(app.name + ".previous")
        shutil.rmtree(previous, ignore_errors=True)
        if app.exists():
            app.rename(previous)
        staged.rename(app)
        shutil.rmtree(previous, ignore_errors=True)
        atomic_write(stamp, (current + "\n").encode("utf-8"), 0o600)
        if was_running:
            runner(["/usr/bin/open", "-g", str(app)], capture_output=True, timeout=30, check=False)
        return {"installed": True, "rebuilt": True}
    finally:
        shutil.rmtree(out, ignore_errors=True)


def helper_source_hash(helper_dir=None):
    """Compute a deterministic SHA-256 over helper/ source files."""
    base = Path(helper_dir) if helper_dir is not None else (ROOT / "helper")
    h = hashlib.sha256()
    for name in HELPER_SOURCE_FILES:
        p = base / name
        if p.is_file():
            h.update(name.encode("utf-8"))
            h.update(b"\0")
            h.update(p.read_bytes())
            h.update(b"\0")
    return h.hexdigest()


def _ensure_helper_launchd(plist_path, *, plist_changed, runner=subprocess.run, sleep_fn=time.sleep):
    """Ensure com.mac-control-lanes.helper is loaded and running after install/rebuild."""
    uid = str(os.getuid())
    domain = f"gui/{uid}"
    service = f"{domain}/{HELPER_LAUNCHD_LABEL}"

    def _run(cmd):
        return runner(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )

    def _is_loaded():
        res = _run(["/bin/launchctl", "print", service])
        return getattr(res, "returncode", 1) == 0

    if not plist_changed and _is_loaded():
        kres = _run(["/bin/launchctl", "kickstart", "-k", service])
        if getattr(kres, "returncode", 1) == 0:
            return True

    _run(["/bin/launchctl", "bootout", service])
    bootstrapped = False
    for attempt in range(5):
        bres = _run(["/bin/launchctl", "bootstrap", domain, str(plist_path)])
        if getattr(bres, "returncode", 1) == 0 or _is_loaded():
            bootstrapped = True
            break
        if attempt < 4:
            sleep_fn(0.3)
    if bootstrapped:
        _run(["/bin/launchctl", "kickstart", "-k", service])
    return bootstrapped


def install_helper(
    *,
    helper_dir=None,
    data_dir=None,
    config_dir=None,
    helper_app=None,
    helper_plist=None,
    helper_socket=None,
    runner=subprocess.run,
    status_fn=None,
    sleep_fn=time.sleep,
):
    """Build Lanes Helper.app only when helper/ source hash changes, and ensure its LaunchAgent runs.

    Returns dict {"installed": bool, "rebuilt": bool, "trusted": bool}.
    """
    hdir = Path(helper_dir) if helper_dir is not None else (ROOT / "helper")
    ddir = Path(data_dir) if data_dir is not None else DATA
    cdir = Path(config_dir) if config_dir is not None else CONFIG.parent
    app = Path(helper_app) if helper_app is not None else HELPER_APP
    plist_path = Path(helper_plist) if helper_plist is not None else HELPER_LAUNCHD_PLIST
    sock_path = Path(helper_socket) if helper_socket is not None else HELPER_SOCKET
    get_status = status_fn or (lambda: helper_client.status(sock_path))

    build_script = hdir / "build.sh"
    if not build_script.is_file() or not (shutil.which("swiftc") or shutil.which("clang")):
        print("INFO Skipping Lanes Helper (Command Line Tools not found; install for Electron background control)")
        return {"installed": False, "rebuilt": False, "trusted": False}

    exe = app / "Contents/MacOS/LanesHelper"
    hash_file = ddir / ".lanes-helper-source-sha256"
    current_hash = helper_source_hash(hdir)
    stored_hash = hash_file.read_text(encoding="utf-8").strip() if hash_file.is_file() else ""
    needs_rebuild = (not exe.is_file()) or (stored_hash != current_hash)
    if not needs_rebuild and _helper_is_adhoc(app) and _stable_signing_identity_available():
        print("INFO Lanes Helper is ad-hoc signed but a stable signing identity is available; re-signing")
        needs_rebuild = True

    rebuilt = False
    if needs_rebuild:
        runner(["/bin/sh", str(build_script), str(ddir)], check=True)
        if not exe.is_file():
            return {"installed": False, "rebuilt": False, "trusted": False}
        atomic_write(hash_file, (current_hash + "\n").encode("utf-8"), 0o600)
        rebuilt = True
    else:
        print("OK   Lanes Helper source unchanged; keeping existing signed app")

    plist = {
        "Label": HELPER_LAUNCHD_LABEL,
        "ProgramArguments": [str(exe)],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ProcessType": "Background",
        "EnvironmentVariables": {
            "MCL_CONFIG_DIR": str(cdir),
            "MCL_HELPER_SOCKET": str(sock_path),
        },
        "StandardOutPath": str(ddir / "helper.stdout.log"),
        "StandardErrorPath": str(ddir / "helper.stderr.log"),
    }
    raw = plistlib.dumps(plist, fmt=plistlib.FMT_XML)
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    plist_changed = (not plist_path.exists()) or (plist_path.read_bytes() != raw)
    if plist_changed:
        atomic_write(plist_path, raw, 0o644)

    st = get_status()
    if rebuilt or plist_changed or st is None:
        # Ad-hoc signatures change on every build, and a stale grant then blocks re-granting. A stable
        # identity keeps its grant across rebuilds, so never reset it automatically.
        if rebuilt and _helper_is_adhoc(app) and not (st and st.get("ok") and st.get("trusted") in (True, 1)):
            runner(
                ["/usr/bin/tccutil", "reset", "Accessibility", HELPER_LAUNCHD_LABEL],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
            )
        _ensure_helper_launchd(
            plist_path,
            plist_changed=plist_changed,
            runner=runner,
            sleep_fn=sleep_fn,
        )
        # A restarted helper can report untrusted for a moment while macOS re-checks its existing grant.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            st = get_status()
            if st is not None and (not rebuilt or st.get("trusted") in (True, 1)):
                break
            sleep_fn(0.2)

    trusted = bool(st and st.get("ok") and st.get("trusted") in (True, 1))
    if trusted:
        print("OK   Lanes Helper running (Accessibility granted)")
    else:
        print(f"INFO Lanes Helper installed at {app}; grant Accessibility in System Settings for Electron background control.")
    return {"installed": True, "rebuilt": rebuilt, "trusted": trusted}


def _helper_is_adhoc(app):
    try:
        res = subprocess.run(["/usr/bin/codesign", "-dv", str(app)], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return "Signature=adhoc" in (res.stderr or "")


def _stable_signing_identity_available():
    if os.environ.get("MCL_HELPER_SIGN_IDENTITY", "") == "-":
        return False
    try:
        res = subprocess.run(
            ["/usr/bin/security", "find-identity", "-p", "codesigning"],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    out = res.stdout or ""
    return any(name in out for name in ('"Mac Control Lanes Local Signing"', "Developer ID Application", "Apple Development"))


def ensure_helper_accessibility(
    app=HELPER_APP,
    *,
    helper_socket=HELPER_SOCKET,
    runner=subprocess.run,
    status_fn=None,
    sleep_fn=time.sleep,
    poll_interval=2.0,
    timeout=60.0,
):
    """Open Accessibility Settings for Lanes Helper and poll up to `timeout` seconds (non-fatal)."""
    get_status = status_fn or (lambda: helper_client.status(helper_socket))
    st = get_status()
    if st and st.get("ok") and st.get("trusted") in (True, 1):
        return True
    runner(["/usr/bin/open", ACCESSIBILITY_PANE], check=False)
    print(
        f"Grant Lanes Helper ({app}) Accessibility in System Settings "
        f"(waiting up to {int(timeout)}s; continuing if not granted)...",
        flush=True,
    )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        sleep_fn(poll_interval)
        st = get_status()
        if st and st.get("ok") and st.get("trusted") in (True, 1):
            print("OK   Lanes Helper running (Accessibility granted)")
            return True
    print(
        f"WARN Lanes Helper Accessibility not granted within {int(timeout)}s; continuing "
        "(enable Lanes Helper.app in System Settings -> Privacy & Security -> Accessibility later)."
    )
    return False


def install_launchd_agent(node=None):
    path_parts = DEFAULT_LAUNCHD_PATH.split(os.pathsep)
    recorded = node or _recorded_node()
    if recorded:
        node_dir = str(Path(recorded).parent)
        if node_dir and node_dir not in path_parts:
            path_parts.insert(0, node_dir)
    plist = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": ["/bin/sh", str(CURRENT / "update.sh")],
        "RunAtLoad": True,
        "StartInterval": 21600,
        "EnvironmentVariables": {
            "PATH": os.pathsep.join(path_parts),
        },
        "StandardOutPath": str(DATA / "autoupdate.stdout.log"),
        "StandardErrorPath": str(DATA / "autoupdate.stderr.log"),
    }
    raw = plistlib.dumps(plist, fmt=plistlib.FMT_XML)
    LAUNCHD_PLIST.parent.mkdir(parents=True, exist_ok=True)
    changed = not LAUNCHD_PLIST.exists() or LAUNCHD_PLIST.read_bytes() != raw
    if changed:
        atomic_write(LAUNCHD_PLIST, raw, 0o644)
    uid = str(os.getuid())
    subprocess.run(["/bin/launchctl", "bootout", f"gui/{uid}/{LAUNCHD_LABEL}"],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    subprocess.run(["/bin/launchctl", "bootstrap", f"gui/{uid}", str(LAUNCHD_PLIST)],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def _disable_desktop(text):
    """Change only the root boolean, preserving nested keys, comments and formatting."""
    cfg = tomllib.loads(text)
    if "desktop" not in cfg:
        return "desktop = false\n" + text
    if cfg["desktop"] is False:
        return text
    for match in re.finditer(r"=[ \t]*(true)\b", text):
        candidate = text[:match.start(1)] + "false" + text[match.end(1):]
        try:
            if tomllib.loads(candidate).get("desktop") is False:
                return candidate
        except tomllib.TOMLDecodeError:
            continue
    raise ValueError("Cannot set top-level desktop = false in config.toml")


def _prompt_detect_profiles(detect_mod, *, auto_profiles=True, browser_only=False, dry=False):
    """Preview or apply the same additive config update; only prompt when applying."""
    existing_text = CONFIG.read_bytes().decode() if CONFIG.is_file() else None
    text = existing_text
    added = []
    if auto_profiles:
        try:
            detected = detect_mod.detect_profiles()
            skip = tomllib.loads(existing_text or "").get("skip_profiles", [])
            detected = [p for p in detected if p["directory"] not in skip and p["id"] not in skip]
            added, rendered = detect_mod.render_config_update(detected, existing_text)
        except ValueError:
            if not dry:
                raise
            # A preview (e.g. the launchd updater, which macOS may deny Chrome's data) lists no new profiles.
            added, rendered = [], existing_text
        if added:
            text = rendered
            if not dry:
                print(f"Detected {len(added)} new Chrome profile(s):")
                for p in added:
                    acct = f" <{p['account']}>" if p.get("account") else ""
                    print(f"  - [profiles.{p['id']}] {p['directory']}: {p['label']}{acct}")
                prompt = f"Write {len(added)} profile(s) to {CONFIG}? [Y/n] "
                if sys.stdin.isatty() and input(prompt).strip().lower() not in ("", "y", "yes"):
                    print("Skipped writing detected profiles to config.toml.")
                    text = existing_text
    if text is None:
        text = "" if browser_only else EXAMPLE.read_bytes().decode()
    if browser_only:
        text = _disable_desktop(text)
    if not dry and text != existing_text:
        atomic_write(CONFIG, text.encode())
        print(f"Wrote {CONFIG} (mode 0600).")
    return added, tomllib.loads(text)


def _bootstrap_skip_reason(cfg, skip_chrome_bootstrap):
    if not cfg.get("desktop", True):
        return "desktop disabled"
    if chrome_transport(cfg) == "cdp":
        return "native CDP"
    if skip_chrome_bootstrap:
        return "--skip-chrome-bootstrap"
    return None


def run(dry, auto_update=True, skip_chrome_bootstrap=False, peekaboo_only=False, no_wait=False,
        auto_profiles=True, browser_only=False):
    if browser_only and peekaboo_only:
        raise ValueError("--browser-only and --peekaboo-only cannot be combined")
    cfg = load(CONFIG if CONFIG.exists() else EXAMPLE)
    paths = resolved_paths(cfg)
    desktop = not browser_only and cfg.get("desktop", True)
    if desktop or peekaboo_only:
        print(f"1. Peekaboo {PEEK_VERSION} (app and CLI) -> {paths['peekaboo_cli']} / {paths['peekaboo_app']}")
        print("2. Peekaboo permissions -> Accessibility & Screen Recording")
    else:
        print("1–2. Peekaboo, macOS permissions and Lanes Helper -> skipped (desktop disabled)")
    if peekaboo_only:
        if dry:
            print("Dry run complete. No changes made.")
            return 0
        if sys.platform != "darwin" or int(platform.mac_ver()[0].split(".")[0]) < 15:
            raise ValueError("Peekaboo requires macOS 15 or newer")
        with tempfile.TemporaryDirectory(dir=DATA) as temp:
            install_peekaboo(Path(temp), paths)
        granted = ensure_peekaboo_permissions(paths, wait=not no_wait)
        return 0 if granted else 2
    detect_mod = _load_module("detect_profiles", "detect-profiles.py")
    new_profiles, cfg = _prompt_detect_profiles(
        detect_mod, auto_profiles=auto_profiles, browser_only=browser_only, dry=True,
    )
    servers = lanes(cfg)
    changes = client_sync.plan(cfg, servers)
    if not auto_profiles:
        print("3. Chrome profiles -> skipped (--no-auto-profiles)")
    elif new_profiles:
        print(f"3. Chrome profiles -> {len(new_profiles)} new profile(s) detected for {CONFIG}")
    else:
        print(f"3. Chrome profiles -> {CONFIG}")
    print(f"4. Engines & clients -> Patchright 1.64.3 and Playwright MCP 0.0.85 -> {DEPS}")
    print(f"   Release symlink -> {CURRENT}")
    print(f"   Launchers -> {BIN}")
    print(f"   Auto-update launchd agent -> {'enabled (every 6h + login)' if auto_update else 'disabled (--no-auto-update)'}")
    print("   Servers:", ", ".join(servers))
    for path, old, new in changes:
        print("   " + ("Current " if old == new else "Merge   ") + str(path))
    if not changes:
        print("   No client detected. Rerun after installing a client or set client_paths.")
    reason = _bootstrap_skip_reason(cfg, skip_chrome_bootstrap)
    print("5. Bootstrap Chrome extension -> " + (f"skipped ({reason})" if reason else "automated via Peekaboo"))
    print("6. Verify -> doctor.sh")
    if dry:
        print("Dry run complete. No changes made.")
        return 0

    if sys.platform != "darwin" or int(platform.mac_ver()[0].split(".")[0]) < 15:
        raise ValueError("Mac Control Lanes requires macOS 15 or newer")
    node = shutil.which("node")
    if not node or not shutil.which("npm") or int(
        subprocess.check_output([node, "-p", "process.versions.node.split('.')[0]"], text=True)
    ) < 20:
        raise ValueError("Install Node.js 20+ and npm on PATH, then rerun")

    # Step 1 & 2: Peekaboo first, then permissions, then Lanes Helper.
    if desktop:
        with tempfile.TemporaryDirectory(dir=DATA) as temp:
            install_peekaboo(Path(temp), paths)
        ensure_peekaboo_permissions(paths)
        helper_res = install_helper()
        if helper_res.get("installed") and not helper_res.get("trusted"):
            ensure_helper_accessibility()

    # Step 3: Auto-detect Chrome profiles (prompt on TTY, auto-merge non-interactively).
    _prompt_detect_profiles(detect_mod, auto_profiles=auto_profiles, browser_only=browser_only)

    # Reload config in case newly detected profiles were written.
    cfg = load(CONFIG)
    repo = cfg.get("repo", DEFAULT_REPO)
    servers = lanes(cfg)
    changes = client_sync.plan(cfg, servers)

    # Step 4: Engines, release staging, launchers, client registration, auto-update.
    with tempfile.TemporaryDirectory(dir=DATA) as temp:
        install_engines(Path(temp))
        stage_release(Path(temp))
    write_runtime(node, repo)
    install_tab_group_extension_and_host(cfg)
    if desktop and cfg.get("desktop_engine", "peekaboo") == "native":
        native = install_native_app(cfg)
        print("Mac Control Lanes app: " + (native.get("error") or native.get("skipped")
              or ("built and installed" if native.get("rebuilt") else "up to date")))
    client_sync.apply(changes)
    if auto_update:
        install_launchd_agent()

    # Step 5: Bootstrap Chrome extension via Peekaboo.
    bootstrap_rc = 0
    if not _bootstrap_skip_reason(cfg, skip_chrome_bootstrap):
        bootstrap_mod = _load_module("bootstrap_chrome", "bootstrap-chrome.py")
        bootstrap_rc = bootstrap_mod.bootstrap_all(cfg) or 0

    # Step 6: Doctor verification.
    print("\nRunning doctor checks...")
    doctor_rc = doctor.main() or 0
    print("Restart MCP clients to load their server lists.")
    if doctor_rc:
        print(f"Doctor checks failed (exit {doctor_rc}).", file=sys.stderr)
    if bootstrap_rc or doctor_rc:
        print("Setup finished with problems (see WARN/FAIL lines above).")
        return 1
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-auto-update", action="store_true", help="Do not install the launchd auto-update agent")
    parser.add_argument(
        "--skip-chrome-bootstrap",
        action="store_true",
        help="Skip automated Playwright Extension installation and pairing via Peekaboo",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--browser-only", action="store_true",
        help="Disable the local desktop lane; skip permissions, Lanes Helper and foreground Chrome setup",
    )
    mode.add_argument(
        "--peekaboo-only",
        action="store_true",
        help="Install Peekaboo and check/open macOS Privacy panes, then stop before Chrome setup",
    )
    parser.add_argument(
        "--no-wait",
        action="store_true",
        help="With --peekaboo-only, exit 2 instead of polling if permissions are still missing",
    )
    parser.add_argument(
        "--no-auto-profiles",
        action="store_true",
        help="Do not automatically add detected Chrome profiles to config.toml",
    )
    args = parser.parse_args(argv)
    options = dict(
        auto_update=not args.no_auto_update,
        skip_chrome_bootstrap=args.skip_chrome_bootstrap,
        peekaboo_only=args.peekaboo_only,
        no_wait=args.no_wait,
        auto_profiles=not args.no_auto_profiles,
        browser_only=args.browser_only,
    )
    if args.dry_run:
        return run(True, **options)
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (DATA / ".install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return run(False, **options)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        raise SystemExit(main())
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error))
