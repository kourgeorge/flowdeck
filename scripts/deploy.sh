#!/usr/bin/env bash
# Deploy Flowdeck on the production server: pull the latest code, build it, and
# (re)start the backend and frontend as systemd services that also start on boot.
#
# Run it from the repo on the server, the first time and after every change:
#   sudo ./scripts/deploy.sh [--no-pull] [--user NAME] [--dry-run]
#
#   --no-pull    Skip "git pull" (deploy the code that is already checked out).
#   --user NAME  Account the services run as (default: the one that ran sudo).
#   --dry-run    Print the filled-in unit files and every command, change nothing.
#                Does not need root.
#
# The build happens before any service is touched, so a failed pull, uv sync or
# npm build exits here and the site keeps running the previous version.
# For local development keep using scripts/start_flowdeck.sh instead.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
FRONTEND_DIR="$ROOT_DIR/frontend"
UNIT_DIR="/etc/systemd/system"
UNITS="flowdeck-backend flowdeck-frontend"
BACKEND_URL="http://127.0.0.1:8002/health"
FRONTEND_URL="http://127.0.0.1:4173/"
# uvicorn imports the whole analysis stack before it opens the port, which takes
# well over "a few seconds" on a cold start, so poll instead of one fixed sleep.
HEALTH_WAIT_SECONDS=60

ORIG_ARGS=("$@")
DRY_RUN=0
DO_PULL=1
DEPLOY_USER="${SUDO_USER:-}"

usage() { sed -n '2,15p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --no-pull) DO_PULL=0 ;;
    --user)
      [ $# -ge 2 ] || { echo "error: --user needs a name" >&2; exit 2; }
      DEPLOY_USER="$2"; shift ;;
    --user=*) DEPLOY_USER="${1#--user=}" ;;
    -h|--help) usage; exit 0 ;;
    *) echo "error: unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

say() { echo "[deploy] $*"; }
die() { echo "[deploy] error: $*" >&2; exit 1; }
show() { echo "+ $*"; }

CURRENT_USER="$(id -un)"
if [ -z "$DEPLOY_USER" ]; then
  if [ "$DRY_RUN" = 1 ]; then
    DEPLOY_USER="$CURRENT_USER"
  else
    die "no deploy user. Run with sudo from your own account, or pass --user NAME."
  fi
fi

if [ "$DRY_RUN" = 0 ]; then
  [ "$(id -u)" = 0 ] || die "run this with sudo: sudo ./scripts/deploy.sh (or use --dry-run)."
  command -v systemctl >/dev/null 2>&1 || die "systemctl not found; this script needs a systemd server."
  id "$DEPLOY_USER" >/dev/null 2>&1 || die "user '$DEPLOY_USER' does not exist."
  [ "$DEPLOY_USER" != root ] || die "refusing to run Flowdeck as root. Run sudo from your own account or pass --user NAME."
fi

# systemd splits ExecStart on spaces and sed below uses | as its separator, so a
# path with either would produce a broken unit file. Refuse instead of guessing.
case "$ROOT_DIR" in
  *[[:space:]]*|*'|'*) die "repo path '$ROOT_DIR' contains a space or '|'; move the repo to a plain path." ;;
esac

# Run a command as the deploy user (git, uv and npm must not create root-owned
# files inside the user's repo). In dry-run only print it.
as_user() {
  if [ "$CURRENT_USER" = "$DEPLOY_USER" ]; then
    show "$*"
    [ "$DRY_RUN" = 1 ] || "$@"
  else
    show "sudo -u $DEPLOY_USER -H $*"
    [ "$DRY_RUN" = 1 ] || sudo -u "$DEPLOY_USER" -H "$@"
  fi
}

# Run a command as root. In dry-run only print it.
as_root() {
  show "$*"
  [ "$DRY_RUN" = 1 ] || "$@"
}

user_home() {
  local home=""
  if command -v getent >/dev/null 2>&1; then
    home="$(getent passwd "$DEPLOY_USER" 2>/dev/null | cut -d: -f6 || true)"
  fi
  [ -n "$home" ] || home="$(eval echo "~$DEPLOY_USER" 2>/dev/null || true)"
  case "$home" in "~"*) home="" ;; esac
  echo "$home"
}

# Find a command the way the deploy user sees it. nvm and the uv installer only
# add themselves to PATH in shell start-up files, which systemd and plain sudo
# never read, so try a login shell, then an interactive one, then the usual
# install folders.
find_user_cmd() {
  local name="$1" found="" home
  if [ "$CURRENT_USER" = "$DEPLOY_USER" ]; then
    found="$(command -v "$name" 2>/dev/null || true)"
  elif [ "$DRY_RUN" = 0 ]; then
    found="$(sudo -u "$DEPLOY_USER" -H bash -lc "command -v $name" 2>/dev/null | tail -n 1 || true)"
    [ -n "$found" ] || found="$(sudo -u "$DEPLOY_USER" -H bash -ic "command -v $name" 2>/dev/null | tail -n 1 || true)"
  fi
  case "$found" in /*) ;; *) found="" ;; esac
  if [ -z "$found" ]; then
    home="$(user_home)"
    if [ -n "$home" ]; then
      case "$name" in
        npm) found="$(ls -d "$home"/.nvm/versions/node/*/bin/npm 2>/dev/null | sort -V | tail -n 1 || true)" ;;
        uv) for c in "$home/.local/bin/uv" "$home/.cargo/bin/uv"; do
              [ -x "$c" ] && { found="$c"; break; }
            done ;;
      esac
    fi
  fi
  if [ -z "$found" ]; then
    for c in "/usr/local/bin/$name" "/usr/bin/$name"; do
      [ -x "$c" ] && { found="$c"; break; }
    done
  fi
  echo "$found"
}

cd "$ROOT_DIR"
if [ "$DRY_RUN" = 1 ]; then
  say "DRY RUN: nothing will be pulled, built, written or restarted."
fi
say "repo: $ROOT_DIR"
say "user: $DEPLOY_USER"

UV_BIN="$(find_user_cmd uv)"
NPM_BIN="$(find_user_cmd npm)"
if [ -z "$UV_BIN" ]; then
  [ "$DRY_RUN" = 1 ] || die "uv not found for user $DEPLOY_USER. Install it: https://docs.astral.sh/uv/"
  UV_BIN="/path/to/uv"; say "warning: uv not found; a real run would stop here."
fi
if [ -z "$NPM_BIN" ]; then
  [ "$DRY_RUN" = 1 ] || die "npm not found for user $DEPLOY_USER. Install Node.js (see docs/DEPLOYMENT_UBUNTU.md)."
  NPM_BIN="/path/to/npm"; say "warning: npm not found; a real run would stop here."
fi
NPM_DIR="$(dirname "$NPM_BIN")"
UV_DIR="$(dirname "$UV_BIN")"
# npm and "npm run build" start node through "#!/usr/bin/env node", so node's
# folder (the one npm lives in) must be on PATH for the build and the service.
SYSTEM_PATH="/usr/local/bin:/usr/bin:/bin"
path_with() {
  local out="$SYSTEM_PATH" dir
  for dir in "$@"; do
    case ":$out:" in *":$dir:"*) ;; *) out="$dir:$out" ;; esac
  done
  echo "$out"
}
BUILD_PATH="$(path_with "$UV_DIR" "$NPM_DIR")"
SERVICE_PATH="$(path_with "$NPM_DIR")"

# --- a. Update the code -------------------------------------------------------
if [ "$DO_PULL" = 1 ]; then
  say "step 1: update the code"
  # Only tracked files: untracked ones (local .env, logs) are normal on the
  # server. Never stash or reset: those are someone's edits.
  dirty="$(git -C "$ROOT_DIR" status --porcelain --untracked-files=no 2>/dev/null || true)"
  if [ -n "$dirty" ]; then
    if [ "$DRY_RUN" = 1 ]; then
      say "warning: uncommitted changes to tracked files; a real run would refuse to pull."
    else
      echo "$dirty" >&2
      die "the working tree has uncommitted changes (above). Commit or undo them, or use --no-pull."
    fi
  fi
  old_head="$(git -C "$ROOT_DIR" rev-parse HEAD 2>/dev/null || echo none)"
  as_user git pull --ff-only
  if [ "$DRY_RUN" = 0 ]; then
    new_head="$(git -C "$ROOT_DIR" rev-parse HEAD)"
    # bash reads this file while it runs, so a pull that changed it would make
    # the rest of this run a mix of old and new lines. Start the new one instead.
    if [ "$old_head" != "$new_head" ] && \
       ! git -C "$ROOT_DIR" diff --quiet "$old_head" "$new_head" -- scripts/deploy.sh; then
      say "deploy.sh itself changed; running the new version."
      exec bash "$ROOT_DIR/scripts/deploy.sh" --no-pull ${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"}
    fi
  fi
else
  say "step 1: not updating the code (--no-pull)"
fi

# --- b. Install deps and build ------------------------------------------------
say "step 2: install dependencies and build"
as_user env "PATH=$BUILD_PATH" "$UV_BIN" sync --project "$ROOT_DIR"
cd "$FRONTEND_DIR"
as_user env "PATH=$BUILD_PATH" "$NPM_BIN" ci
as_user env "PATH=$BUILD_PATH" "$NPM_BIN" run build
cd "$ROOT_DIR"

# --- c. Write the units -------------------------------------------------------
# uv sync just made .venv, so it is the normal answer. The conda/venv fallback
# only matters when someone points UV_PROJECT_ENVIRONMENT elsewhere; sudo drops
# those variables unless it is run as "sudo -E".
PYTHON_BIN=""
if [ -x "$ROOT_DIR/.venv/bin/python" ]; then
  PYTHON_BIN="$ROOT_DIR/.venv/bin/python"
elif [ "$DRY_RUN" = 1 ]; then
  # A real run's uv sync above creates it, so show what that run would write.
  PYTHON_BIN="$ROOT_DIR/.venv/bin/python"
elif [ -n "${VIRTUAL_ENV:-}" ] && [ -x "$VIRTUAL_ENV/bin/python" ]; then
  PYTHON_BIN="$VIRTUAL_ENV/bin/python"
elif [ -n "${CONDA_PREFIX:-}" ] && [ -x "$CONDA_PREFIX/bin/python" ]; then
  PYTHON_BIN="$CONDA_PREFIX/bin/python"
else
  die "no Python found: $ROOT_DIR/.venv/bin/python is missing and no venv/conda env is active (use sudo -E to keep it)."
fi
case "$PYTHON_BIN$NPM_BIN" in
  *[[:space:]]*|*'|'*) die "Python ($PYTHON_BIN) or npm ($NPM_BIN) path contains a space or '|'." ;;
esac

# Escape a value for the right-hand side of a sed s||| command.
sed_rhs() { printf '%s' "$1" | sed -e 's/[\\&|]/\\&/g'; }

TEMPLATE_ROOT="/home/george/repositories/flowdeck"
fill_unit() {
  local unit="$1"
  sed \
    -e "s|$TEMPLATE_ROOT/.venv/bin/python|$(sed_rhs "$PYTHON_BIN")|g" \
    -e "s|$TEMPLATE_ROOT|$(sed_rhs "$ROOT_DIR")|g" \
    -e "s|^User=.*|User=$(sed_rhs "$DEPLOY_USER")|" \
    -e "s|^Environment=PATH=.*|Environment=PATH=$(sed_rhs "$SERVICE_PATH")|" \
    -e "s|^ExecStart=[^ ]*/npm |ExecStart=$(sed_rhs "$NPM_BIN") |" \
    "$SCRIPT_DIR/$unit.service"
}

say "step 3: write the systemd units"
FIRST_INSTALL=0
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
for unit in $UNITS; do
  target="$UNIT_DIR/$unit.service"
  [ -f "$target" ] || FIRST_INSTALL=1
  fill_unit "$unit" > "$TMP_DIR/$unit.service"
  if [ "$DRY_RUN" = 1 ]; then
    echo "----- $target -----"
    cat "$TMP_DIR/$unit.service"
    echo "----- end $target -----"
  fi
  if [ -f "$target" ] && cmp -s "$TMP_DIR/$unit.service" "$target"; then
    say "$target unchanged"
  else
    as_root install -m 0644 "$TMP_DIR/$unit.service" "$target"
  fi
done

# --- d. First time: stop the hand-started processes ---------------------------
if [ "$FIRST_INSTALL" = 1 ]; then
  # Processes from start_flowdeck.sh still hold ports 8002/4173 and would make
  # the new services fail to bind (and then restart forever).
  say "step 4: first install, stopping processes started by start_flowdeck.sh"
  as_root bash "$SCRIPT_DIR/stop_flowdeck.sh"
else
  say "step 4: units were already installed, nothing to stop by hand"
fi

# --- e. Enable, restart, check ------------------------------------------------
say "step 5: enable and restart the services"
as_root systemctl daemon-reload
# shellcheck disable=SC2086
as_root systemctl enable $UNITS
# shellcheck disable=SC2086
as_root systemctl restart $UNITS

show "curl $BACKEND_URL and $FRONTEND_URL (wait up to ${HEALTH_WAIT_SECONDS}s)"
if [ "$DRY_RUN" = 1 ]; then
  say "dry run finished; nothing was changed."
  exit 0
fi

# Any HTTP answer counts as "up": this checks the process listens, not app logic.
port_answers() { curl -s -o /dev/null --max-time 3 "$1"; }

failed=""
for pair in "flowdeck-backend $BACKEND_URL" "flowdeck-frontend $FRONTEND_URL"; do
  unit="${pair%% *}"; url="${pair#* }"
  waited=0
  until port_answers "$url"; do
    if [ "$waited" -ge "$HEALTH_WAIT_SECONDS" ]; then
      failed="$failed $unit"; break
    fi
    sleep 2; waited=$((waited + 2))
  done
done

# shellcheck disable=SC2086
systemctl --no-pager status $UNITS || true
if [ -n "$failed" ]; then
  for unit in $failed; do
    echo "[deploy] error: $unit did not answer. See: journalctl -u $unit -n 100 --no-pager" >&2
  done
  exit 1
fi
say "done: backend on :8002 and frontend on :4173 are up and will start on boot."
