#!/bin/bash
# Pull the latest changes for the target branch, sync dependencies if needed,
# reload systemd, restart the GoSmart Dictionary Service, and verify port 8081.

# ------------------------------------------------------------------------------
# Configuration
# ------------------------------------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

BRANCH="${BRANCH:-dev}"
REMOTE="${REMOTE:-origin}"
SERVICE_NAME="${SERVICE_NAME:-uvicorn-gosmart-ds.service}"
PORT="${PORT:-8081}"
STARTUP_TIMEOUT="${STARTUP_TIMEOUT:-60}"

DO_PULL=true
FORCE_SYNC=false
SKIP_SYNC=false
SHOW_HELP=false

set -euo pipefail

# Always operate on the repository this script lives in.
cd "${SCRIPT_DIR}"

# ------------------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------------------
log()  { printf '\033[1;34m[reload]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[reload]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m[reload] ERROR:\033[0m %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

Pulls the latest fast-forward changes from git, syncs Python dependencies with
uv if pyproject.toml or uv.lock changed, reloads systemd, restarts the Uvicorn
service, and waits until the service is listening on the configured port.

Options:
  -b, --branch NAME     Git branch to checkout and pull (default: ${BRANCH}).
  -r, --remote NAME     Git remote name (default: ${REMOTE}).
  -s, --service NAME    systemd service unit name (default: ${SERVICE_NAME}).
  -p, --port PORT       Port to verify after restart (default: ${PORT}).
  -t, --timeout SECS    Seconds to wait for port readiness (default: ${STARTUP_TIMEOUT}).
      --no-pull         Skip git fetch/checkout/pull; only reload and restart.
      --sync            Always run 'uv sync --frozen' before restarting.
      --no-sync         Skip automatic 'uv sync --frozen' even if lockfile changed.
  -h, --help            Show this help message.

Environment overrides:
  BRANCH, REMOTE, SERVICE_NAME, PORT, STARTUP_TIMEOUT
EOF
}

find_uv() {
  if command -v uv >/dev/null 2>&1; then
    command -v uv
  elif [[ -x "${HOME}/.local/bin/uv" ]]; then
    printf '%s' "${HOME}/.local/bin/uv"
  elif [[ -x "/root/.local/bin/uv" ]]; then
    printf '%s' "/root/.local/bin/uv"
  else
    return 1
  fi
}

# ------------------------------------------------------------------------------
# Argument parsing
# ------------------------------------------------------------------------------
while [[ $# -gt 0 ]]; do
  case "$1" in
    -b|--branch)
      shift
      [[ $# -gt 0 ]] || die "--branch requires a branch name."
      BRANCH="$1"
      ;;
    -r|--remote)
      shift
      [[ $# -gt 0 ]] || die "--remote requires a remote name."
      REMOTE="$1"
      ;;
    -s|--service)
      shift
      [[ $# -gt 0 ]] || die "--service requires a systemd unit name."
      SERVICE_NAME="$1"
      ;;
    -p|--port)
      shift
      [[ $# -gt 0 ]] || die "--port requires a port number."
      PORT="$1"
      ;;
    -t|--timeout)
      shift
      [[ $# -gt 0 ]] || die "--timeout requires a number of seconds."
      STARTUP_TIMEOUT="$1"
      ;;
    --no-pull)
      DO_PULL=false
      ;;
    --sync)
      FORCE_SYNC=true
      ;;
    --no-sync)
      SKIP_SYNC=true
      ;;
    -h|--help)
      SHOW_HELP=true
      ;;
    *)
      die "Unknown option: $1 (see --help)."
      ;;
  esac
  shift
done

if [[ "${SHOW_HELP}" == true ]]; then
  usage
  exit 0
fi

[[ "${PORT}" =~ ^[0-9]+$ ]] || die "Port must be numeric: '${PORT}'."
[[ "${STARTUP_TIMEOUT}" =~ ^[0-9]+$ ]] || die "Timeout must be numeric: '${STARTUP_TIMEOUT}'."

SUDO=""
if [[ "${EUID}" -ne 0 ]]; then
  command -v sudo >/dev/null 2>&1 || die "Must run as root or have sudo available."
  SUDO="sudo"
fi

command -v systemctl >/dev/null 2>&1 || die "systemctl is not available."
command -v ss >/dev/null 2>&1 || die "ss is not available."

# ------------------------------------------------------------------------------
# 1. Pull latest code from git
# ------------------------------------------------------------------------------
NEED_SYNC=false
if [[ "${DO_PULL}" == true ]]; then
  command -v git >/dev/null 2>&1 || die "git is not installed or not on PATH."
  git rev-parse --is-inside-work-tree >/dev/null 2>&1 || die "Not inside a git repository."

  # Block if tracked files have uncommitted changes; tolerate untracked local files.
  if ! git diff --quiet || ! git diff --cached --quiet; then
    die "Working tree has uncommitted changes to tracked files. Commit or stash them first."
  fi

  OLD_HEAD="$(git rev-parse HEAD)"
  CURRENT_BRANCH="$(git rev-parse --abbrev-ref HEAD)"
  log "Current branch: ${CURRENT_BRANCH} ($(git rev-parse --short HEAD))"

  log "Fetching from '${REMOTE}' (with prune)..."
  git fetch --prune "${REMOTE}"

  git rev-parse --verify --quiet "refs/remotes/${REMOTE}/${BRANCH}" >/dev/null \
    || die "Remote branch '${REMOTE}/${BRANCH}' does not exist."

  if [[ "${CURRENT_BRANCH}" != "${BRANCH}" ]]; then
    if git show-ref --verify --quiet "refs/heads/${BRANCH}"; then
      log "Switching to branch '${BRANCH}'..."
      git checkout "${BRANCH}"
    else
      log "Creating local '${BRANCH}' tracking '${REMOTE}/${BRANCH}'..."
      git checkout --track "${REMOTE}/${BRANCH}"
    fi
  fi

  log "Fast-forwarding '${BRANCH}' from '${REMOTE}/${BRANCH}'..."
  git pull --ff-only "${REMOTE}" "${BRANCH}"

  NEW_HEAD="$(git rev-parse HEAD)"
  if [[ "${OLD_HEAD}" == "${NEW_HEAD}" ]]; then
    log "Already up to date at $(git log -n 1 --oneline)."
  else
    log "Updated $(git rev-parse --short "${OLD_HEAD}")..$(git rev-parse --short "${NEW_HEAD}"):"
    git log --oneline "${OLD_HEAD}..${NEW_HEAD}"

    if ! git diff --quiet "${OLD_HEAD}" "${NEW_HEAD}" -- pyproject.toml uv.lock; then
      NEED_SYNC=true
    fi
  fi
fi

# ------------------------------------------------------------------------------
# 2. Sync Python dependencies if needed
# ------------------------------------------------------------------------------
if [[ "${SKIP_SYNC}" == false && ( "${FORCE_SYNC}" == true || "${NEED_SYNC}" == true ) ]]; then
  UV_BIN="$(find_uv)" || die "Dependency files changed, but 'uv' was not found on PATH or in ~/.local/bin."
  log "Syncing virtual environment with '${UV_BIN} sync --frozen'..."
  "${UV_BIN}" sync --frozen
elif [[ "${NEED_SYNC}" == true && "${SKIP_SYNC}" == true ]]; then
  warn "pyproject.toml or uv.lock changed, but --no-sync was specified."
fi

# ------------------------------------------------------------------------------
# 3. Reload systemd and restart service
# ------------------------------------------------------------------------------
RESTART_TIME="$(date '+%Y-%m-%d %H:%M:%S')"

log "Reloading systemd daemon..."
${SUDO} systemctl daemon-reload

log "Restarting ${SERVICE_NAME}..."
${SUDO} systemctl restart "${SERVICE_NAME}"

# ------------------------------------------------------------------------------
# 4. Wait for service startup and verify port
# ------------------------------------------------------------------------------
log "Waiting up to ${STARTUP_TIMEOUT}s for ${SERVICE_NAME} to listen on port ${PORT}..."
ELAPSED=0
LISTENING=false
while [[ "${ELAPSED}" -lt "${STARTUP_TIMEOUT}" ]]; do
  if ! ${SUDO} systemctl is-active --quiet "${SERVICE_NAME}"; then
    warn "${SERVICE_NAME} is no longer active."
    ${SUDO} journalctl -u "${SERVICE_NAME}" --since "${RESTART_TIME}" --no-pager || true
    die "${SERVICE_NAME} failed during startup."
  fi

  if ss -tln 2>/dev/null | grep -qE ":${PORT}[[:space:]]"; then
    LISTENING=true
    break
  fi

  sleep 2
  ELAPSED=$((ELAPSED + 2))
done

if [[ "${LISTENING}" != true ]]; then
  warn "Timed out waiting for port ${PORT} after ${STARTUP_TIMEOUT}s."
  ${SUDO} journalctl -u "${SERVICE_NAME}" --since "${RESTART_TIME}" --no-pager || true
  die "${SERVICE_NAME} did not start listening on port ${PORT} within ${STARTUP_TIMEOUT}s."
fi

log "Listening socket:"
${SUDO} ss -tulpn 2>/dev/null | grep -E ":${PORT}[[:space:]]" || true

log "Recent startup logs:"
${SUDO} journalctl -u "${SERVICE_NAME}" --since "${RESTART_TIME}" --no-pager | tail -n 15 || true

log "Done. ${SERVICE_NAME} is active and serving on port ${PORT}."
