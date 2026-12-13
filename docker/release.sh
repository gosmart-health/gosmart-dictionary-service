#!/usr/bin/env bash
# ==============================================================================
# Build and optionally publish the GoSmart Dictionary Service Docker image.
# Usable both manually and from CI/CD (PR validation or release).
#
# Target Docker Hub repository:
#   imanabu/gosmart-dictionary-service
#
# Examples:
#   ./docker/release.sh                              # Multi-arch build-only (no push)
#   ./docker/release.sh --load                       # Build for host arch & load locally
#   ./docker/release.sh --push --latest              # Multi-arch build & push to Docker Hub
#   ./docker/release.sh --push --tag v0.3.0 --latest # Push explicit tag + version + latest
#   ./docker/release.sh --dry-run --push             # Print docker buildx command & exit
# ==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
DOCKERFILE="${SCRIPT_DIR}/Dockerfile"

IMAGE_NAME="${DOCKER_IMAGE:-imanabu/gosmart-dictionary-service}"
PLATFORMS="${DOCKER_PLATFORMS:-linux/amd64,linux/arm64}"
BUILDER_NAME="${DOCKER_BUILDER_NAME:-gosmart-multiarch}"

MODE="build"          # build | load | push
DRY_RUN="false"
NO_CACHE="false"
TAG_LATEST="false"
CUSTOM_TAGS=()

usage() {
    cat <<'EOF'
Usage: ./docker/release.sh [OPTIONS]

Options:
  --push                Build and push multi-arch image to Docker Hub
  --load                Build for the local host architecture and load into local Docker
  --tag TAG             Add an explicit tag (repeatable)
  --latest              Also tag the image as :latest
  --image REPO          Override Docker Hub repo (default: imanabu/gosmart-dictionary-service)
  --platform PLATFORMS  Override target platforms (default: linux/amd64,linux/arm64)
  --no-cache            Disable Docker layer cache
  --dry-run             Print resolved tags and buildx command without executing
  -h, --help            Show this help message

Environment Variables:
  DOCKER_IMAGE          Override image repository (default: imanabu/gosmart-dictionary-service)
  DOCKER_PLATFORMS      Override target platforms (default: linux/amd64,linux/arm64)
  DOCKERHUB_USERNAME    Docker Hub username (optional; used for non-interactive login on --push)
  DOCKERHUB_TOKEN       Docker Hub access token / password (used with DOCKERHUB_USERNAME on --push)
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --push)
            MODE="push"
            shift
            ;;
        --load)
            MODE="load"
            shift
            ;;
        --tag)
            [[ $# -lt 2 ]] && { echo "Error: --tag requires a value" >&2; exit 1; }
            CUSTOM_TAGS+=("$2")
            shift 2
            ;;
        --latest)
            TAG_LATEST="true"
            shift
            ;;
        --image)
            [[ $# -lt 2 ]] && { echo "Error: --image requires a value" >&2; exit 1; }
            IMAGE_NAME="$2"
            shift 2
            ;;
        --platform)
            [[ $# -lt 2 ]] && { echo "Error: --platform requires a value" >&2; exit 1; }
            PLATFORMS="$2"
            shift 2
            ;;
        --no-cache)
            NO_CACHE="true"
            shift
            ;;
        --dry-run)
            DRY_RUN="true"
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            usage >&2
            exit 1
            ;;
    esac
done

cd "${REPO_ROOT}"

# Extract version from pyproject.toml
APP_VERSION="$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml | head -n1)"
APP_VERSION="${APP_VERSION:-0.0.0}"

# Extract short Git SHA if available
if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    GIT_SHA="$(git rev-parse --short=7 HEAD 2>/dev/null || echo "unknown")"
else
    GIT_SHA="unknown"
fi

# Build tag list
TAGS=()
if [[ ${#CUSTOM_TAGS[@]} -gt 0 ]]; then
    for t in "${CUSTOM_TAGS[@]}"; do
        TAGS+=("${IMAGE_NAME}:${t}")
    done
else
    TAGS+=("${IMAGE_NAME}:${APP_VERSION}")
    if [[ "${GIT_SHA}" != "unknown" ]]; then
        TAGS+=("${IMAGE_NAME}:sha-${GIT_SHA}")
    fi
fi

if [[ "${TAG_LATEST}" == "true" ]]; then
    TAGS+=("${IMAGE_NAME}:latest")
fi

# Deduplicate tags while preserving order
UNIQUE_TAGS=()
for t in "${TAGS[@]}"; do
    seen=false
    for u in "${UNIQUE_TAGS[@]+"${UNIQUE_TAGS[@]}"}"; do
        if [[ "$u" == "$t" ]]; then
            seen=true
            break
        fi
    done
    if [[ "$seen" == "false" ]]; then
        UNIQUE_TAGS+=("$t")
    fi
done

# --load only supports a single platform in docker buildx
if [[ "${MODE}" == "load" && "${PLATFORMS}" == *","* ]]; then
    HOST_ARCH="$(uname -m)"
    case "${HOST_ARCH}" in
        x86_64|amd64)   PLATFORMS="linux/amd64" ;;
        aarch64|arm64)  PLATFORMS="linux/arm64" ;;
        *)              PLATFORMS="linux/amd64" ;;
    esac
    echo "Notice: --load only supports a single platform; using ${PLATFORMS}"
fi

BUILD_ARGS=(
    docker buildx build
    --file "${DOCKERFILE}"
    --platform "${PLATFORMS}"
    --build-arg "APP_VERSION=${APP_VERSION}"
    --build-arg "VCS_REF=${GIT_SHA}"
)

for t in "${UNIQUE_TAGS[@]}"; do
    BUILD_ARGS+=(--tag "$t")
done

if [[ "${NO_CACHE}" == "true" ]]; then
    BUILD_ARGS+=(--no-cache)
fi

case "${MODE}" in
    push) BUILD_ARGS+=(--push) ;;
    load) BUILD_ARGS+=(--load) ;;
    build) ;; # build-only: verifies multi-arch build in buildx cache without pushing or loading
esac

BUILD_ARGS+=(".")

echo "============================================================"
echo " GoSmart Dictionary Service Docker Build"
echo " Image     : ${IMAGE_NAME}"
echo " Version   : ${APP_VERSION} (${GIT_SHA})"
echo " Platforms : ${PLATFORMS}"
echo " Mode      : ${MODE}"
echo " Tags      : ${UNIQUE_TAGS[*]}"
echo "============================================================"

if [[ "${DRY_RUN}" == "true" ]]; then
    printf 'Dry-run command:\n  '
    printf '%q ' "${BUILD_ARGS[@]}"
    printf '\n'
    exit 0
fi

# Ensure buildx builder exists for multi-arch builds
if [[ "${PLATFORMS}" == *","* ]]; then
    if ! docker buildx inspect "${BUILDER_NAME}" >/dev/null 2>&1; then
        echo "Creating buildx builder '${BUILDER_NAME}'..."
        docker buildx create --name "${BUILDER_NAME}" --driver docker-container --use
    else
        docker buildx use "${BUILDER_NAME}"
    fi
fi

# Authenticate to Docker Hub if credentials are provided and pushing
if [[ "${MODE}" == "push" ]]; then
    if [[ -n "${DOCKERHUB_USERNAME:-}" && -n "${DOCKERHUB_TOKEN:-}" ]]; then
        echo "Logging in to Docker Hub as ${DOCKERHUB_USERNAME}..."
        printf '%s' "${DOCKERHUB_TOKEN}" | docker login -u "${DOCKERHUB_USERNAME}" --password-stdin
    else
        echo "Notice: DOCKERHUB_USERNAME/DOCKERHUB_TOKEN not set; relying on existing docker login session."
    fi
fi

"${BUILD_ARGS[@]}"
