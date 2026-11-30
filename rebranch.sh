#!/bin/bash
# After a PR to dev get merged, it will squash MY_DEV_BRANCH, so
# 1. Fetch and Checkout the dev branch
# 2. Delete the local $MY_DEV_BRANCH
# 3. Branch the new $MY_DEV_BRANCH
#
# MY_DEV_BRANCH is NOT hardcoded here: it is read from the local, untracked .env
# file so this script never has to be edited and every developer can pick their
# own branch name. Precedence: CLI argument > environment variable > .env file.
# See .env.example for the documented template entry.

# ------------------------------------------------------------------------------
# Configuration
# ------------------------------------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${ENV_FILE:-${SCRIPT_DIR}/.env}"  # dotenv file that holds MY_DEV_BRANCH

PUSH_AFTER_REBRANCH=false   # true (or --push) publishes the recreated branch
ALLOW_DIRTY=false           # true (or --force) auto-stashes instead of aborting
SHOW_HELP=false
CLI_MY_DEV_BRANCH=""        # branch name passed as a positional argument

# Values already present in the caller's environment win over the .env file.
ENV_MY_DEV_BRANCH="${MY_DEV_BRANCH:-}"
ENV_BASE_BRANCH="${BASE_BRANCH:-}"
ENV_REMOTE="${REMOTE:-}"

set -euo pipefail

# Always operate on the repository this script lives in.
cd "${SCRIPT_DIR}"

# ------------------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------------------
log()  { printf '\033[1;34m[rebranch]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[rebranch]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m[rebranch] ERROR:\033[0m %s\n' "$*" >&2; exit 1; }

# Reads a single KEY from a dotenv-style file *without* sourcing/executing it
# (.env holds secrets and values that are not necessarily valid shell code).
# - skips commented-out lines, tolerates an `export ` prefix and CRLF endings
# - strips surrounding quotes and unquoted trailing `# comment` text
# - the last occurrence wins, like most dotenv loaders
read_env_value() {
  local key="$1" file="$2" line value="" parsed first last
  [[ -f "${file}" ]] || return 0
  while IFS= read -r line || [[ -n "${line}" ]]; do
    line="${line%$'\r'}"
    [[ "${line}" =~ ^[[:space:]]*(export[[:space:]]+)?${key}[[:space:]]*=(.*)$ ]] || continue
    parsed="${BASH_REMATCH[2]}"
    parsed="${parsed#"${parsed%%[![:space:]]*}"}"    # trim leading whitespace
    first="${parsed:0:1}"
    last="${parsed: -1}"
    if [[ "${#parsed}" -ge 2 && ( "${first}" == '"' || "${first}" == "'" ) && "${last}" == "${first}" ]]; then
      parsed="${parsed:1:${#parsed}-2}"              # strip matching quotes
    else
      parsed="${parsed%%[[:space:]]#*}"              # drop inline comment
      parsed="${parsed%"${parsed##*[![:space:]]}"}"  # trim trailing whitespace
    fi
    value="${parsed}"
  done < "${file}"
  printf '%s' "${value}"
}

# ------------------------------------------------------------------------------
# Argument parsing
# ------------------------------------------------------------------------------
while [[ $# -gt 0 ]]; do
  case "$1" in
    -p|--push)     PUSH_AFTER_REBRANCH=true ;;
    -f|--force)    ALLOW_DIRTY=true ;;
    -e|--env-file) shift
                   [[ $# -gt 0 ]] || die "--env-file requires a path argument."
                   ENV_FILE="$1" ;;
    -h|--help)     SHOW_HELP=true ;;
    --)            shift
                   while [[ $# -gt 0 ]]; do CLI_MY_DEV_BRANCH="$1"; shift; done
                   break ;;
    -*)            die "Unknown option: $1 (see --help)." ;;
    *)             CLI_MY_DEV_BRANCH="$1" ;;
  esac
  shift
done

# ------------------------------------------------------------------------------
# Resolve settings: CLI argument > process environment > .env file > default
# ------------------------------------------------------------------------------
[[ -f "${ENV_FILE}" ]] || warn "Dotenv file '${ENV_FILE}' not found -- using CLI/environment values only."

FILE_MY_DEV_BRANCH="$(read_env_value MY_DEV_BRANCH "${ENV_FILE}")"
FILE_BASE_BRANCH="$(read_env_value BASE_BRANCH "${ENV_FILE}")"
FILE_REMOTE="$(read_env_value REMOTE "${ENV_FILE}")"

BASE_BRANCH="${ENV_BASE_BRANCH:-${FILE_BASE_BRANCH:-dev}}"  # branch the PR merged into
REMOTE="${ENV_REMOTE:-${FILE_REMOTE:-origin}}"              # git remote name

if [[ -n "${CLI_MY_DEV_BRANCH}" ]]; then
  MY_DEV_BRANCH="${CLI_MY_DEV_BRANCH}"
  MY_DEV_BRANCH_SOURCE="command line argument"
elif [[ -n "${ENV_MY_DEV_BRANCH}" ]]; then
  MY_DEV_BRANCH="${ENV_MY_DEV_BRANCH}"
  MY_DEV_BRANCH_SOURCE="environment variable"
elif [[ -n "${FILE_MY_DEV_BRANCH}" ]]; then
  MY_DEV_BRANCH="${FILE_MY_DEV_BRANCH}"
  MY_DEV_BRANCH_SOURCE="${ENV_FILE}"
else
  MY_DEV_BRANCH=""
  MY_DEV_BRANCH_SOURCE=""
fi

usage() {
  cat <<EOF
Usage: $(basename "$0") [options] [my-dev-branch-name]

Recreates your personal development branch from an up-to-date "${BASE_BRANCH}" after a
squash-merged pull request made the old branch diverge from the remote history.

The branch name lives in your local, untracked .env file, so this script is shared
as-is and every developer can use their own branch:
    MY_DEV_BRANCH=<your-branch-name>        # e.g. MY_DEV_BRANCH=mt-dev
Precedence: [my-dev-branch-name] argument > \$MY_DEV_BRANCH env var > ${ENV_FILE}

Options:
  -p, --push            Push the recreated branch to "${REMOTE}" and set upstream.
  -f, --force           Auto-stash uncommitted changes instead of aborting.
  -e, --env-file PATH   Read settings from PATH (default: ${ENV_FILE}).
  -h, --help            Show this help message.

Also overridable via environment or .env:
  BASE_BRANCH           Integration branch to rebranch from (default: dev)
  REMOTE                Git remote name (default: origin)
EOF
}

if [[ "${SHOW_HELP}" == true ]]; then
  usage
  exit 0
fi

if [[ -z "${MY_DEV_BRANCH}" ]]; then
  die "MY_DEV_BRANCH is not set.
Add it to your local (untracked) ${ENV_FILE}:
    MY_DEV_BRANCH=<your-branch-name>      # e.g. MY_DEV_BRANCH=mt-dev
or supply it directly:
    MY_DEV_BRANCH=<your-branch-name> $(basename "$0")
    $(basename "$0") <your-branch-name>"
fi

command -v git >/dev/null 2>&1 || die "git is not installed or not on PATH."
git rev-parse --is-inside-work-tree >/dev/null 2>&1 || die "Not inside a git repository."
git check-ref-format --branch "${MY_DEV_BRANCH}" >/dev/null 2>&1 \
  || die "'${MY_DEV_BRANCH}' is not a valid git branch name."

log "Personal dev branch: ${MY_DEV_BRANCH} (from ${MY_DEV_BRANCH_SOURCE})"
log "Base branch: ${BASE_BRANCH} | Remote: ${REMOTE}"

# ------------------------------------------------------------------------------
# 0. Sanity checks: never destroy uncommitted work
# ------------------------------------------------------------------------------
if [[ -n "$(git status --porcelain)" ]]; then
  if [[ "${ALLOW_DIRTY}" == true ]]; then
    STASH_REF="rebranch-autostash-$(date +%Y%m%d-%H%M%S)"
    warn "Working tree is dirty -- stashing changes as '${STASH_REF}'."
    git stash push --include-untracked --message "${STASH_REF}" >/dev/null
    log "Stashed. Restore later with: git stash pop"
  else
    die "Working tree has uncommitted changes. Commit/stash them first, or re-run with --force."
  fi
fi

CURRENT_BRANCH="$(git rev-parse --abbrev-ref HEAD)"
log "Current branch: ${CURRENT_BRANCH}"

# ------------------------------------------------------------------------------
# 1. Fetch and checkout the base (dev) branch, then fast-forward it
# ------------------------------------------------------------------------------
log "Fetching from '${REMOTE}' (with prune)..."
git fetch --prune "${REMOTE}"

git rev-parse --verify --quiet "refs/remotes/${REMOTE}/${BASE_BRANCH}" >/dev/null \
  || die "Remote branch '${REMOTE}/${BASE_BRANCH}' does not exist."

if git show-ref --verify --quiet "refs/heads/${BASE_BRANCH}"; then
  log "Checking out local '${BASE_BRANCH}'..."
  git checkout "${BASE_BRANCH}"
else
  log "Creating local '${BASE_BRANCH}' tracking '${REMOTE}/${BASE_BRANCH}'..."
  git checkout --track "${REMOTE}/${BASE_BRANCH}"
fi

log "Fast-forwarding '${BASE_BRANCH}' to '${REMOTE}/${BASE_BRANCH}'..."
git pull --ff-only "${REMOTE}" "${BASE_BRANCH}"

# ------------------------------------------------------------------------------
# 2. Delete the stale local $MY_DEV_BRANCH (squash merge rewrote history -> -D)
# ------------------------------------------------------------------------------
if [[ "${BASE_BRANCH}" == "${MY_DEV_BRANCH}" ]]; then
  die "Refusing to delete the base branch '${BASE_BRANCH}'."
fi

if git show-ref --verify --quiet "refs/heads/${MY_DEV_BRANCH}"; then
  OLD_SHA="$(git rev-parse --short "${MY_DEV_BRANCH}")"
  log "Deleting stale local branch '${MY_DEV_BRANCH}' (was at ${OLD_SHA})..."
  git branch -D "${MY_DEV_BRANCH}" >/dev/null
else
  warn "Local branch '${MY_DEV_BRANCH}' does not exist -- nothing to delete."
fi

# ------------------------------------------------------------------------------
# 3. Branch a fresh $MY_DEV_BRANCH off the updated base branch
# ------------------------------------------------------------------------------
log "Creating new '${MY_DEV_BRANCH}' from '${BASE_BRANCH}'..."
git checkout -b "${MY_DEV_BRANCH}" "${BASE_BRANCH}"

# ------------------------------------------------------------------------------
# 4. Optionally publish the recreated branch
# ------------------------------------------------------------------------------
if [[ "${PUSH_AFTER_REBRANCH}" == true ]]; then
  log "Pushing '${MY_DEV_BRANCH}' to '${REMOTE}' and setting upstream..."
  # The old remote branch (if any) holds the pre-squash history, so force-push
  # with lease to keep it safe against concurrent updates.
  git push --force-with-lease --set-upstream "${REMOTE}" "${MY_DEV_BRANCH}"
else
  log "Skipping push (re-run with --push to publish the branch)."
fi

log "Done. '${MY_DEV_BRANCH}' now matches '${REMOTE}/${BASE_BRANCH}' at $(git rev-parse --short HEAD)."
