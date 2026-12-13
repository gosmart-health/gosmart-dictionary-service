<#
.SYNOPSIS
    Build and optionally publish the GoSmart Dictionary Service Docker image (PowerShell 7).

.DESCRIPTION
    Usable manually on Windows 11 (PowerShell 7+) or from CI/CD.
    Target Docker Hub repository: imanabu/gosmart-dictionary-service

.EXAMPLE
    ./docker/release.ps1
    Multi-arch Linux build-only validation (linux/amd64,linux/arm64).

.EXAMPLE
    ./docker/release.ps1 -Load
    Build for the local host architecture and load into local Docker Desktop.

.EXAMPLE
    ./docker/release.ps1 -Push -Latest
    Build multi-arch Linux images and push to Docker Hub with version, sha, and :latest tags.

.EXAMPLE
    ./docker/release.ps1 -DryRun -Push -Tag 0.3.0 -Latest
    Print resolved tags and the docker buildx command without executing.
#>
[CmdletBinding()]
param(
    [switch]$Push,
    [switch]$Load,
    [string[]]$Tag = @(),
    [switch]$Latest,
    [string]$Image = $(if ($env:DOCKER_IMAGE) { $env:DOCKER_IMAGE } else { "imanabu/gosmart-dictionary-service" }),
    [string]$Platform = $(if ($env:DOCKER_PLATFORMS) { $env:DOCKER_PLATFORMS } else { "linux/amd64,linux/arm64" }),
    [switch]$NoCache,
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if ($Push -and $Load) {
    Write-Error "Cannot specify both -Push and -Load."
    exit 1
}

$Mode = if ($Push) { "push" } elseif ($Load) { "load" } else { "build" }

$ScriptDir = $PSScriptRoot
$RepoRoot = (Resolve-Path (Join-Path $ScriptDir "..")).Path
$Dockerfile = Join-Path $ScriptDir "Dockerfile"
$BuilderName = if ($env:DOCKER_BUILDER_NAME) { $env:DOCKER_BUILDER_NAME } else { "gosmart-multiarch" }

Push-Location $RepoRoot
try {
    # Extract version from pyproject.toml
    $AppVersion = "0.0.0"
    $PyProjectPath = Join-Path $RepoRoot "pyproject.toml"
    if (Test-Path $PyProjectPath) {
        $VersionMatch = Select-String -Path $PyProjectPath -Pattern '^version\s*=\s*"([^"]+)"' | Select-Object -First 1
        if ($VersionMatch) {
            $AppVersion = $VersionMatch.Matches[0].Groups[1].Value
        }
    }

    # Extract short Git SHA if available
    $GitSha = "unknown"
    try {
        $ShaOut = & git rev-parse --short=7 HEAD 2>$null
        if ($LASTEXITCODE -eq 0 -and $ShaOut) {
            $GitSha = ($ShaOut | Select-Object -First 1).Trim()
        }
    }
    catch {
        $GitSha = "unknown"
    }

    # Build tag list
    $RawTags = [System.Collections.Generic.List[string]]::new()
    if ($Tag.Count -gt 0) {
        foreach ($t in $Tag) {
            if (-not [string]::IsNullOrWhiteSpace($t)) {
                $RawTags.Add("${Image}:$t")
            }
        }
    }
    else {
        $RawTags.Add("${Image}:${AppVersion}")
        if ($GitSha -ne "unknown") {
            $RawTags.Add("${Image}:sha-${GitSha}")
        }
    }

    if ($Latest) {
        $RawTags.Add("${Image}:latest")
    }

    # Deduplicate tags while preserving order
    $UniqueTags = [System.Collections.Generic.List[string]]::new()
    foreach ($t in $RawTags) {
        if (-not $UniqueTags.Contains($t)) {
            $UniqueTags.Add($t)
        }
    }

    # --load only supports a single platform in docker buildx
    if ($Mode -eq "load" -and $Platform -like "*,*") {
        $Arch = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture
        $Platform = switch ($Arch.ToString()) {
            "Arm64" { "linux/arm64" }
            default { "linux/amd64" }
        }
        Write-Host "Notice: -Load only supports a single platform; using $Platform" -ForegroundColor Yellow
    }

    $BuildArgs = [System.Collections.Generic.List[string]]@(
        "buildx", "build",
        "--file", $Dockerfile,
        "--platform", $Platform,
        "--build-arg", "APP_VERSION=$AppVersion",
        "--build-arg", "VCS_REF=$GitSha"
    )

    foreach ($t in $UniqueTags) {
        $BuildArgs.Add("--tag")
        $BuildArgs.Add($t)
    }

    if ($NoCache) {
        $BuildArgs.Add("--no-cache")
    }

    switch ($Mode) {
        "push" { $BuildArgs.Add("--push") }
        "load" { $BuildArgs.Add("--load") }
        "build" { }
    }

    $BuildArgs.Add(".")

    Write-Host "============================================================"
    Write-Host " GoSmart Dictionary Service Docker Build"
    Write-Host " Image     : $Image"
    Write-Host " Version   : $AppVersion ($GitSha)"
    Write-Host " Platforms : $Platform"
    Write-Host " Mode      : $Mode"
    Write-Host " Tags      : $($UniqueTags -join ' ')"
    Write-Host "============================================================"

    if ($DryRun) {
        $FormattedArgs = ($BuildArgs | ForEach-Object {
            if ($_ -match '\s') { "`"$_`"" } else { $_ }
        }) -join " "
        Write-Host "Dry-run command:"
        Write-Host "  docker $FormattedArgs"
        exit 0
    }

    # Ensure buildx builder exists for multi-arch builds
    if ($Platform -like "*,*") {
        $PrevEAP = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        & docker buildx inspect $BuilderName 2>$null | Out-Null
        $InspectExit = $LASTEXITCODE
        $ErrorActionPreference = $PrevEAP

        if ($InspectExit -ne 0) {
            Write-Host "Creating buildx builder '$BuilderName'..."
            & docker buildx create --name $BuilderName --driver docker-container --use
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        }
        else {
            & docker buildx use $BuilderName
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        }
    }

    # Authenticate to Docker Hub if credentials are provided and pushing
    if ($Mode -eq "push") {
        if ($env:DOCKERHUB_USERNAME -and $env:DOCKERHUB_TOKEN) {
            Write-Host "Logging in to Docker Hub as $($env:DOCKERHUB_USERNAME)..."
            $env:DOCKERHUB_TOKEN | & docker login -u $env:DOCKERHUB_USERNAME --password-stdin
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        }
        else {
            Write-Host "Notice: DOCKERHUB_USERNAME/DOCKERHUB_TOKEN not set; relying on existing docker login session." -ForegroundColor Yellow
        }
    }

    & docker @BuildArgs
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
}
finally {
    Pop-Location
}
