#!/bin/sh
# Auto-update Mac Control Lanes from origin/main with staged tests, atomic swap,
# doctor verification, and automatic rollback on any failure.
#
# Never touches user config (~/.config/mac-control-lanes/config.toml), tokens,
# locks, or running agent sessions. New sessions pick up the updated `current`
# symlink automatically.
set -eu

DATA_DIR="${MCL_DATA_DIR:-$HOME/.local/share/mac-control-lanes}"
CONFIG_DIR="${MCL_CONFIG_DIR:-$HOME/.config/mac-control-lanes}"
REPO_DIR="${MCL_REPO_DIR:-$DATA_DIR/repo}"
RELEASES_DIR="$DATA_DIR/releases"
CURRENT_LINK="$DATA_DIR/current"
LOG_FILE="$DATA_DIR/autoupdate.log"
LOCK_FILE="$DATA_DIR/.update.lock"
PENDING_FILE="$DATA_DIR/.update-pending"
MAX_LOG_LINES=200

mkdir -p -m 700 "$DATA_DIR" "$RELEASES_DIR"

# Find Python 3.11+ for flock, atomic symlink swap, and log capping.
find_python() {
    for py in "${MCL_PYTHON:-python3}" python3.14 python3.13 python3.12 python3.11 /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
        if command -v "$py" >/dev/null 2>&1 && "$py" -I -B -c 'import tomllib, fcntl' 2>/dev/null; then
            printf '%s\n' "$py"
            return 0
        fi
    done
    return 1
}

PY="$(find_python)" || {
    echo "update.sh: Python 3.11+ not found" >&2
    exit 1
}

# Include the recorded Node directory so launchd runs (which have a minimal PATH) can run
# Node-backed staged tests and npm even when Node lives outside Homebrew/system paths.
NODE_BIN_DIR="$("$PY" -I -B -c '
import json, os, pathlib, sys
rt = pathlib.Path(sys.argv[1]) / "runtime.json"
if rt.is_file():
    try:
        node = json.loads(rt.read_text()).get("node", "")
        if node and os.access(node, os.X_OK):
            print(pathlib.Path(node).parent)
    except Exception:
        pass
' "$DATA_DIR" 2>/dev/null || true)"
if [ -n "$NODE_BIN_DIR" ] && [ -d "$NODE_BIN_DIR" ]; then
    case ":${PATH:-}:" in
        *":$NODE_BIN_DIR:"*) ;;
        *) PATH="$NODE_BIN_DIR${PATH:+:$PATH}"; export PATH ;;
    esac
fi

log_msg() {
    ts="$(date '+%Y-%m-%dT%H:%M:%S%z')"
    printf '[%s] %s\n' "$ts" "$1" >> "$LOG_FILE"
    "$PY" -I -B -c '
import pathlib, sys
p = pathlib.Path(sys.argv[1])
limit = int(sys.argv[2])
if p.exists():
    lines = p.read_text(errors="replace").splitlines()
    if len(lines) > limit:
        p.write_text("\n".join(lines[-limit:]) + "\n")
' "$LOG_FILE" "$MAX_LOG_LINES" 2>/dev/null || true
}

notify() {
    title="$1"
    body="$2"
    if [ -n "${MCL_UPDATE_NO_NOTIFY:-}" ]; then
        return 0
    fi
    if [ -n "${MCL_UPDATE_NOTIFY_CMD:-}" ]; then
        "$MCL_UPDATE_NOTIFY_CMD" "$title" "$body" >/dev/null 2>&1 || true
        return 0
    fi
    if [ "$(uname -s)" = "Darwin" ] && [ -x /usr/bin/osascript ]; then
        /usr/bin/osascript -e 'on run argv
display notification (item 1 of argv) with title (item 2 of argv)
end run' "$body" "$title" >/dev/null 2>&1 || true
    fi
}

git_cmd() {
    # Abort stalled transfers (HTTPS: <1 KB/s for 60 s; SSH: dead link after ~75 s) so a hung fetch
    # never blocks later scheduled runs.
    set -- -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=60 "$@"
    GIT_SSH_COMMAND="${GIT_SSH_COMMAND:-ssh -o BatchMode=yes -o ConnectTimeout=20 -o ServerAliveInterval=15 -o ServerAliveCountMax=4}"
    export GIT_SSH_COMMAND
    if [ -n "${MCL_GIT_PLAIN:-}" ] || ! command -v gh >/dev/null 2>&1; then
        GIT_TERMINAL_PROMPT=0 git "$@"
    else
        # Use gh auth for private HTTPS repos without storing any new credentials.
        GIT_TERMINAL_PROMPT=0 git -c credential.helper= -c 'credential.helper=!gh auth git-credential' "$@"
    fi
}

cap_logs() {
    # launchd appends to these forever; keep each under 256 KB (last 64 KB kept).
    "$PY" -I -B -c '
import pathlib, sys
for name in sys.argv[2:]:
    p = pathlib.Path(sys.argv[1]) / name
    try:
        if p.is_file() and not p.is_symlink() and p.stat().st_size > 256 * 1024:
            with p.open("rb") as f:
                f.seek(-64 * 1024, 2)
                tail = f.read()
            p.write_bytes(tail[tail.find(b"\n") + 1:])
    except OSError:
        pass
' "$DATA_DIR" autoupdate.stdout.log autoupdate.stderr.log helper.stdout.log helper.stderr.log 2>/dev/null || true
}

atomic_symlink() {
    target="$1"
    link_path="$2"
    "$PY" -I -B -c '
import os, pathlib, sys
target = sys.argv[1]
link = pathlib.Path(sys.argv[2])
tmp = link.parent / f".{link.name}.tmp.{os.getpid()}"
tmp.unlink(missing_ok=True)
os.symlink(target, tmp)
os.replace(tmp, link)
' "$target" "$link_path"
}

repo_url() {
    if [ -n "${MCL_REPO_URL:-}" ]; then
        printf '%s\n' "$MCL_REPO_URL"
        return 0
    fi
    "$PY" -I -B -c '
import json, pathlib, sys, tomllib
cfg_path = pathlib.Path(sys.argv[1]) / "config.toml"
rt_path = pathlib.Path(sys.argv[2]) / "runtime.json"
repo = "TheMakerOfWorlds/mac-control-lanes"
if cfg_path.is_file():
    try:
        repo = tomllib.loads(cfg_path.read_text()).get("repo", repo)
    except Exception:
        pass
elif rt_path.is_file():
    try:
        repo = json.loads(rt_path.read_text()).get("repo", repo)
    except Exception:
        pass
if "://" in repo or repo.startswith("/") or repo.startswith("git@"):
    print(repo)
else:
    print(f"https://github.com/{repo}.git")
' "$CONFIG_DIR" "$DATA_DIR"
}

# Re-exec under an exclusive flock so overlapping timers never race.
if [ -z "${MCL_UPDATE_LOCKED:-}" ]; then
    exec "$PY" -I -B -c '
import fcntl, os, sys
lock = open(sys.argv[1], "a+")
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(0)
os.set_inheritable(lock.fileno(), True)  # the shell started by exec keeps holding the lock
env = dict(os.environ, MCL_UPDATE_LOCKED="1")
os.execvpe("/bin/sh", ["/bin/sh", sys.argv[2], *sys.argv[3:]], env)
' "$LOCK_FILE" "$0" "$@"
fi

REMOTE_URL="$(repo_url)"

if ! git -C "$REPO_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    if [ -e "$REPO_DIR" ]; then
        if [ "$REPO_DIR" != "$DATA_DIR/repo" ]; then
            log_msg "$REPO_DIR exists but is not a git checkout; refusing to replace it"
            exit 1
        fi
        rm -rf "$REPO_DIR"
    fi
    if ! git_cmd clone --quiet --branch main --single-branch "$REMOTE_URL" "$REPO_DIR" 2>>"$LOG_FILE"; then
        log_msg "clone failed from $REMOTE_URL"
        exit 1
    fi
else
    if [ "$(git -C "$REPO_DIR" config --get remote.origin.url 2>/dev/null || true)" != "$REMOTE_URL" ]; then
        git -C "$REPO_DIR" remote set-url origin "$REMOTE_URL" 2>>"$LOG_FILE" || true
    fi
    if ! git_cmd -C "$REPO_DIR" fetch --quiet origin main 2>>"$LOG_FILE"; then
        log_msg "fetch failed from origin/main"
        exit 1
    fi
fi

REMOTE_SHA="$(git -C "$REPO_DIR" rev-parse origin/main)"
SHORT_SHA="$(printf '%s' "$REMOTE_SHA" | cut -c1-12)"

CURRENT_SHA=""
if [ -L "$CURRENT_LINK" ] && [ -f "$CURRENT_LINK/.release-sha" ]; then
    CURRENT_SHA="$(cat "$CURRENT_LINK/.release-sha" 2>/dev/null || true)"
fi

sync_native_app() {
    # Build/refresh MacControlLanes.app for Macs whose desktop lane uses the native engine. Never fails the
    # update: the installed app (or the Peekaboo fallback) keeps working when a build is skipped or fails.
    MCL_DATA_DIR="$DATA_DIR" MCL_CONFIG_DIR="$CONFIG_DIR" "$PY" -I -B -c '
import json, sys
sys.path.insert(0, sys.argv[1])
import install
res = install.install_native_app()
if res.get("rebuilt") or res.get("error"):
    print(json.dumps(res))
' "$CURRENT_LINK/src" 2>>"$LOG_FILE" | while IFS= read -r line; do log_msg "native app: $line"; done
    return 0
}

sync_helper() {
    # Install or rebuild Lanes Helper when missing or when helper/ source hash changes
    # (preserves Accessibility TCC grant when helper/ sources are unchanged). Returns 1 on failure.
    if [ -d "$CURRENT_LINK/helper" ] && [ "${MCL_SKIP_HELPER_UPDATE:-0}" != "1" ]; then
        if ! HELPER_OUT=$(MCL_DATA_DIR="$DATA_DIR" MCL_CONFIG_DIR="$CONFIG_DIR" "$PY" -I -B -c '
import json, sys
sys.path.insert(0, sys.argv[1])
import install
from settings import CONFIG, load
if CONFIG.is_file() and not load().get("desktop", True):
    sys.exit(0)
res = install.install_helper()
print(json.dumps(res))
' "$CURRENT_LINK/src" 2>>"$LOG_FILE"); then
            log_msg "Lanes Helper install/rebuild failed"
            return 1
        fi
        HELPER_RES=$(printf '%s\n' "$HELPER_OUT" | tail -n 1)
        case "$HELPER_RES" in
            *'"rebuilt": true'*'"trusted": false'*)
                log_msg "Lanes Helper updated and requires Accessibility re-grant"
                notify "Lanes Helper updated" "Lanes Helper updated — re-enable it in Accessibility"
                ;;
        esac
    fi
    return 0
}

provision_release() {
    # Bring launchers, engines and client registrations in line with the active release (as install.sh does).
    MCL_DATA_DIR="$DATA_DIR" MCL_CONFIG_DIR="$CONFIG_DIR" "$PY" -I -B -c '
import json, sys, tempfile, pathlib
sys.path.insert(0, sys.argv[1])
import client_sync, install, settings
runtime = settings.DATA / "runtime.json"
if not runtime.is_file() or not settings.CONFIG.is_file():
    sys.exit(0)  # never installed with install.sh; nothing to provision
cfg = settings.load()
if settings.DEPS.exists():
    with tempfile.TemporaryDirectory(dir=settings.DATA) as temp:
        install.install_engines(pathlib.Path(temp))
install.write_runtime(json.loads(runtime.read_text())["node"], cfg.get("repo", settings.DEFAULT_REPO))
if hasattr(install, "install_tab_group_extension_and_host"):
    install.install_tab_group_extension_and_host(cfg)
if cfg.get("desktop", True):
    install.keep_peekaboo_running(settings.resolved_paths(cfg))
client_sync.apply(client_sync.plan(cfg, settings.lanes(cfg)))
' "$CURRENT_LINK/src" >/dev/null 2>>"$LOG_FILE"
}

run_doctor() {
    # Keep doctor's FAIL lines (and errors) in the log so a rollback is explainable.
    DOCTOR_OUT=$(MCL_PYTHON="$PY" MCL_DATA_DIR="$DATA_DIR" MCL_CONFIG_DIR="$CONFIG_DIR" MCL_DOCTOR_UPDATE=1 "${MCL_DOCTOR_CMD:-$CURRENT_LINK/doctor.sh}" 2>&1) && return 0
    printf '%s\n' "$DOCTOR_OUT" | grep -vE '^(OK|INFO|WARN) ' | tail -n 10 >> "$LOG_FILE"
    return 1
}

prune_releases() {
    # Keep current, the previous release, and any release younger than 7 days (long-running agent
    # sessions still load files from the release they started with); rolled-back ones go after 1 day.
    "$PY" -I -B -c '
import pathlib, shutil, sys, time
releases = pathlib.Path(sys.argv[1])
keep = {pathlib.Path(p).resolve() for p in sys.argv[2:] if p and pathlib.Path(p).exists()}
now = time.time()
for old in releases.iterdir():
    if not old.is_dir() or old.resolve() in keep:
        continue
    max_age = 86400 if (old / ".rolled-back").exists() else 7 * 86400
    if old.stat().st_mtime < now - max_age:
        shutil.rmtree(old, ignore_errors=True)
' "$RELEASES_DIR" "$@"
}

roll_back_to() {
    # roll_back_to PREV_TARGET PREV_DEPS FAILED_DIR
    atomic_symlink "$1" "$CURRENT_LINK"
    if [ -n "$2" ] && [ -d "$2" ]; then
        atomic_symlink "$2" "$DATA_DIR/deps"
    fi
    # Put launchers, instructions and Lanes Helper back in line with the restored release.
    provision_release || true
    sync_helper || true
    # Clients that started during verification may still load files from it; prune it later.
    if [ -n "$3" ] && [ -d "$3" ]; then touch "$3/.rolled-back"; fi
}

cap_logs

# An update interrupted between publishing and verifying (logout, power loss) is finished here.
if [ -f "$PENDING_FILE" ]; then
    P_PREV=$(sed -n 1p "$PENDING_FILE"); P_DEPS=$(sed -n 2p "$PENDING_FILE"); P_STAGE=$(sed -n 3p "$PENDING_FILE")
    if [ -L "$CURRENT_LINK" ] && [ "$(readlink "$CURRENT_LINK")" = "$P_STAGE" ] && ! { provision_release && run_doctor; }; then
        if [ -n "$P_PREV" ] && [ -d "$P_PREV" ]; then
            roll_back_to "$P_PREV" "$P_DEPS" "$P_STAGE"
            log_msg "interrupted update $(basename "$P_STAGE") failed verification; rolled back to $P_PREV"
            CURRENT_SHA="$(cat "$CURRENT_LINK/.release-sha" 2>/dev/null || true)"
        fi
    fi
    rm -f "$PENDING_FILE"
fi

if [ "$REMOTE_SHA" = "$CURRENT_SHA" ]; then
    # Retry a helper build that failed or is missing (cheap no-op when the source hash already matches).
    sync_helper || true
    sync_native_app
    printf 'no change (already at %s)\n' "$SHORT_SHA"
    exit 0
fi

PREV_TARGET=""
if [ -L "$CURRENT_LINK" ]; then
    PREV_TARGET="$(readlink "$CURRENT_LINK")"
fi
PREV_DEPS=""
if [ -L "$DATA_DIR/deps" ]; then
    PREV_DEPS="$(readlink "$DATA_DIR/deps")"
fi

STAMP="$(date '+%Y%m%d%H%M%S')"
STAGE_DIR="$RELEASES_DIR/rel-${SHORT_SHA}-${STAMP}-$$"
mkdir -p -m 700 "$STAGE_DIR"

cleanup_stage() {
    if [ -n "${STAGE_DIR:-}" ] && [ -d "$STAGE_DIR" ] && [ -z "${KEEP_STAGE:-}" ]; then
        if [ ! -L "$CURRENT_LINK" ] || [ "$(readlink "$CURRENT_LINK")" != "$STAGE_DIR" ]; then
            rm -rf "$STAGE_DIR"
        fi
    fi
}
trap cleanup_stage EXIT

# Export origin/main cleanly into the staging directory.
if ! git -C "$REPO_DIR" archive --format=tar "$REMOTE_SHA" | tar -xf - -C "$STAGE_DIR"; then
    log_msg "failed to archive $SHORT_SHA into $STAGE_DIR"
    exit 1
fi
printf '%s\n' "$REMOTE_SHA" > "$STAGE_DIR/.release-sha"
chmod +x "$STAGE_DIR/install.sh" "$STAGE_DIR/doctor.sh" "$STAGE_DIR/update.sh" "$STAGE_DIR/python.sh" 2>/dev/null || true

# Run GUI-free unit tests and dry-run install against the staged release.
if ! MCL_PYTHON="$PY" "$STAGE_DIR/python.sh" -m unittest discover -s "$STAGE_DIR/tests" -q >/dev/null 2>>"$LOG_FILE"; then
    log_msg "staged unit tests failed for $SHORT_SHA; keeping current release"
    exit 1
fi
if ! MCL_PYTHON="$PY" "$STAGE_DIR/python.sh" "$STAGE_DIR/tests/ssh-mcp-client-selftest.py" >/dev/null 2>>"$LOG_FILE"; then
    log_msg "staged ssh selftest failed for $SHORT_SHA; keeping current release"
    exit 1
fi
if ! MCL_PYTHON="$PY" MCL_DATA_DIR="$DATA_DIR" MCL_CONFIG_DIR="$CONFIG_DIR" "$STAGE_DIR/install.sh" --dry-run >/dev/null 2>>"$LOG_FILE"; then
    log_msg "staged dry-run install failed for $SHORT_SHA; keeping current release"
    exit 1
fi

# Record what to roll back to before publishing, so an interrupted run is finished next time.
printf '%s\n%s\n%s\n' "$PREV_TARGET" "$PREV_DEPS" "$STAGE_DIR" > "$PENDING_FILE"
# Atomically swap `current` to the new release, keeping the previous release intact.
atomic_symlink "$STAGE_DIR" "$CURRENT_LINK"

# Launchers, engines, client registrations and managed instructions (0600 backups), then Lanes Helper.

VERIFY_STEP="provisioning"
if provision_release && { sync_helper || notify "Lanes Helper not rebuilt" "Kept the installed Lanes Helper; retrying on the next update check."; } \
    && VERIFY_STEP="doctor.sh" && run_doctor; then
    :
else
    if [ -n "$PREV_TARGET" ] && [ -d "$PREV_TARGET" ]; then
        roll_back_to "$PREV_TARGET" "$PREV_DEPS" "$STAGE_DIR"
        KEEP_STAGE=1
        rm -f "$PENDING_FILE"
        prune_releases "$PREV_TARGET"
        log_msg "$VERIFY_STEP failed for $SHORT_SHA; rolled back to $PREV_TARGET"
        notify "Mac Control Lanes rolled back" "Update $SHORT_SHA failed $VERIFY_STEP and was rolled back."
    else
        rm -f "$STAGE_DIR/.release-sha" "$PENDING_FILE"  # keep it active (nothing else to run) but retry next run
        log_msg "$VERIFY_STEP failed for $SHORT_SHA; no previous release to roll back to"
        notify "Mac Control Lanes update failed" "Update $SHORT_SHA failed $VERIFY_STEP."
    fi
    exit 1
fi

rm -f "$PENDING_FILE"
prune_releases "$STAGE_DIR" "$PREV_TARGET"
sync_native_app

log_msg "updated to $SHORT_SHA (previous: ${PREV_TARGET:-none})"
notify "Mac Control Lanes updated" "Updated to $SHORT_SHA. New agent sessions will use it."
exit 0
