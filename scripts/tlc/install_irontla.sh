#!/usr/bin/env bash
# Download and verify a prebuilt IronTLA binary (and companion Linux GPU runner)
# from GitHub Releases into $IRONTLA_DIR (default: <repo>/lib).
#
# Select any release without modifying Specular:
#   IRONTLA_VERSION=v1.0.8 ./scripts/tlc/install_irontla.sh
#   ./scripts/tlc/install_irontla.sh --version latest

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

REPO="${IRONTLA_REPO:-miolini/irontla}"
VERSION="${IRONTLA_VERSION:-latest}"
DEST_DIR="${IRONTLA_DIR:-$PROJECT_ROOT/lib}"
INSTALL_LINUX_GPU_RUNNER=true

usage() {
    cat <<'EOF'
Usage: install_irontla.sh [--version TAG|latest] [--dir DIR] [--no-gpu-runner]

Options:
  --version TAG      Release tag to install (e.g. v1.0.8 or latest; default: $IRONTLA_VERSION or latest)
  --dir DIR          Destination directory (default: $IRONTLA_DIR or <repo>/lib)
  --repo OWNER/REPO  GitHub repository (default: $IRONTLA_REPO or miolini/irontla)
  --no-gpu-runner    Skip downloading the companion irontla-gpu-runner on Linux
  -h, --help         Show this help and exit
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --version) VERSION="${2:?--version requires a value}"; shift 2 ;;
        --dir) DEST_DIR="${2:?--dir requires a value}"; shift 2 ;;
        --repo) REPO="${2:?--repo requires a value}"; shift 2 ;;
        --no-gpu-runner) INSTALL_LINUX_GPU_RUNNER=false; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Error: unknown argument '$1'" >&2; usage >&2; exit 2 ;;
    esac
done

fetch_file() {
    local url="$1" out="$2"
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL -o "$out" "$url"
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$out" "$url"
    else
        echo "Error: curl or wget is required to download IronTLA." >&2
        exit 1
    fi
}

resolve_latest_tag() {
    local url="https://github.com/${REPO}/releases/latest"
    local api_url="https://api.github.com/repos/${REPO}/releases/latest"
    local loc="" tag=""
    if command -v curl >/dev/null 2>&1; then
        loc="$(curl -fsSI "$url" 2>/dev/null | awk 'tolower($1)=="location:"{print $2}' | tr -d '\r' | tail -n 1 || true)"
        tag="${loc##*/}"
        if [ -z "$tag" ] || [ "$tag" = "latest" ]; then
            tag="$(curl -fsSL "$api_url" 2>/dev/null | sed -n 's/.*"tag_name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -n 1 || true)"
        fi
    elif command -v wget >/dev/null 2>&1; then
        loc="$(wget --max-redirect=0 --server-response "$url" 2>&1 | awk 'tolower($1)=="location:"{print $2}' | tr -d '\r' | tail -n 1 || true)"
        tag="${loc##*/}"
        if [ -z "$tag" ] || [ "$tag" = "latest" ]; then
            tag="$(wget -qO- "$api_url" 2>/dev/null | sed -n 's/.*"tag_name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -n 1 || true)"
        fi
    else
        echo "Error: curl or wget is required to resolve the latest IronTLA release." >&2
        exit 1
    fi
    if [ -z "$tag" ] || [ "$tag" = "latest" ]; then
        echo "Error: could not resolve latest release tag from $url" >&2
        exit 1
    fi
    printf '%s\n' "$tag"
}

verify_sha256() {
    local sums_file="$1" asset_name="$2" file_path="$3"
    local expected actual
    expected="$(awk -v name="$asset_name" '$2 == name || $2 == "*" name {print $1; exit}' "$sums_file")"
    if [ -z "$expected" ]; then
        echo "Error: $asset_name not found in SHA256SUMS.txt" >&2
        exit 1
    fi
    if command -v sha256sum >/dev/null 2>&1; then
        actual="$(sha256sum "$file_path" | awk '{print $1}')"
    elif command -v shasum >/dev/null 2>&1; then
        actual="$(shasum -a 256 "$file_path" | awk '{print $1}')"
    else
        echo "Error: sha256sum or shasum is required to verify downloads." >&2
        exit 1
    fi
    if [ "$expected" != "$actual" ]; then
        echo "Error: SHA-256 mismatch for $asset_name (expected $expected, got $actual)" >&2
        exit 1
    fi
}

OS="$(uname -s)"
ARCH="$(uname -m)"
case "${OS}:${ARCH}" in
    Darwin:arm64|Darwin:aarch64) PLATFORM="arm64-darwin" ;;
    Darwin:x86_64)               PLATFORM="x86_64-darwin" ;;
    Linux:aarch64|Linux:arm64)   PLATFORM="arm64-linux" ;;
    Linux:x86_64|Linux:amd64)    PLATFORM="x86_64-linux" ;;
    Linux:riscv64)               PLATFORM="riscv64-linux" ;;
    *)
        echo "Error: unsupported platform ${OS}/${ARCH}." >&2
        exit 1
        ;;
esac

if [ "$VERSION" = "latest" ]; then
    VERSION="$(resolve_latest_tag)"
elif [[ "$VERSION" != v* ]]; then
    VERSION="v${VERSION}"
fi

BASE_URL="https://github.com/${REPO}/releases/download/${VERSION}"
ASSET="irontla-${VERSION}-${PLATFORM}"

# Test the download on the destination filesystem before replacing a working installation.
mkdir -p "$DEST_DIR"
TMP_DIR="$(mktemp -d "$DEST_DIR/.irontla-install-XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT

echo "Installing IronTLA ${VERSION} (${PLATFORM}) into ${DEST_DIR}..."
fetch_file "${BASE_URL}/SHA256SUMS.txt" "${TMP_DIR}/SHA256SUMS.txt"
fetch_file "${BASE_URL}/${ASSET}" "${TMP_DIR}/${ASSET}"
verify_sha256 "${TMP_DIR}/SHA256SUMS.txt" "${ASSET}" "${TMP_DIR}/${ASSET}"

chmod +x "${TMP_DIR}/${ASSET}"
mv "${TMP_DIR}/${ASSET}" "${TMP_DIR}/irontla"

# Older Linux releases shipped a separate Vulkan runner.
if [ "$INSTALL_LINUX_GPU_RUNNER" = true ] && { [ "$PLATFORM" = "x86_64-linux" ] || [ "$PLATFORM" = "arm64-linux" ]; }; then
    RUNNER_ASSET="irontla-gpu-runner-${VERSION}-${PLATFORM}"
    if grep -qE "[[:space:]]\*?${RUNNER_ASSET}$" "${TMP_DIR}/SHA256SUMS.txt"; then
        fetch_file "${BASE_URL}/${RUNNER_ASSET}" "${TMP_DIR}/${RUNNER_ASSET}"
        verify_sha256 "${TMP_DIR}/SHA256SUMS.txt" "${RUNNER_ASSET}" "${TMP_DIR}/${RUNNER_ASSET}"
        chmod +x "${TMP_DIR}/${RUNNER_ASSET}"
        mv "${TMP_DIR}/${RUNNER_ASSET}" "${TMP_DIR}/irontla-gpu-runner"
    fi
fi

VERSION_OUT=""
STATUS=0
VERSION_OUT="$("${TMP_DIR}/irontla" -version 2>&1)" || STATUS=$?
if [ "$STATUS" -ne 0 ]; then
    echo "Error: downloaded irontla binary failed self-check (-version exited with status ${STATUS})." >&2
    if [ -n "$VERSION_OUT" ]; then
        echo "$VERSION_OUT" | head -n 5 >&2
    fi
    if [ "$STATUS" -eq 132 ]; then
        echo "Hint: exit 132 (SIGILL) usually means this CPU lacks instructions required by the release binary (e.g. AVX2/x86-64-v3)." >&2
    fi
    exit 1
fi
if [ -f "${TMP_DIR}/irontla-gpu-runner" ]; then
    mv -f "${TMP_DIR}/irontla-gpu-runner" "${DEST_DIR}/irontla-gpu-runner"
fi
mv -f "${TMP_DIR}/irontla" "${DEST_DIR}/irontla"
echo "Installed: $(printf '%s\n' "$VERSION_OUT" | head -n 1)"
