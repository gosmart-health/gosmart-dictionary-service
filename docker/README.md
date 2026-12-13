# Docker Support & Release Guide

All Docker build files, compose definitions, and release scripts live in `./docker/`.

Target Docker Hub repository:
- `imanabu/gosmart-dictionary-service` (`docker push imanabu/gosmart-dictionary-service:<tagname>`)
- Target platforms: `linux/amd64`, `linux/arm64`

## Quick Start (Local Build & Run)

### 1. Build for your local architecture

**Windows 11 (PowerShell 7):**

```powershell
./docker/release.ps1 -Load
```

**Linux / macOS (Bash):**

```bash
./docker/release.sh --load
```

### 2. Run with Docker

```bash
docker run --rm -p 8081:8081 --env-file .env \
  -e GOSMART_DS_DB_CONNECTION_URI=bolt://host.docker.internal:7688 \
  imanabu/gosmart-dictionary-service:0.3.0
```

Or using Docker Compose from `./docker/`:

```bash
docker compose -f docker/docker-compose.yaml up --build
```

You can also invoke other CLI subcommands (`mcp`, `bootstrap`, `ingest-dicom`, `ingest-clinical-terms`):

```bash
docker run --rm --env-file .env imanabu/gosmart-dictionary-service:0.3.0 bootstrap
```

## Multi-Arch Build & Manual Release to Docker Hub

### Dry run (preview tags and `docker buildx` command)

```powershell
# PowerShell 7 (Windows 11)
./docker/release.ps1 -DryRun -Push -Latest
```

```bash
# Bash (Linux / macOS)
./docker/release.sh --dry-run --push --latest
```

### Multi-arch build only (verifies both `linux/amd64` and `linux/arm64` without pushing)

```powershell
# PowerShell 7 (Windows 11)
./docker/release.ps1
```

```bash
# Bash (Linux / macOS)
./docker/release.sh
```

### Publish to Docker Hub

Log in interactively (`docker login`) or set `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN`, then run:

```powershell
# PowerShell 7 (Windows 11)
./docker/release.ps1 -Push -Latest
./docker/release.ps1 -Push -Tag 0.3.0 -Latest
```

```bash
# Bash (Linux / macOS)
./docker/release.sh --push --latest
./docker/release.sh --push --tag 0.3.0 --latest
```

## CI/CD Integration

The GitHub Actions workflow [`.github/workflows/docker-release.yml`](../.github/workflows/docker-release.yml) calls `./docker/release.sh`:
- **Pull requests to `main`**: Runs multi-arch (`linux/amd64,linux/arm64`) **build-only** validation.
- **Pushes to `main` / `v*` tags**: Runs build-only by default. To enable automatic Docker Hub publishing in the future, configure repository secrets `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` and set repository variable `DOCKERHUB_AUTO_RELEASE=true`.
- **Manual trigger (`workflow_dispatch`)**: Allows triggering a build or `--push` directly from the GitHub Actions UI.
