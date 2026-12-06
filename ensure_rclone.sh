#!/bin/bash
# Ensure the latest upstream rclone binary lives in /workspace/.local/bin/rclone
# so RunPod's host bind-mount overwrite of /usr/bin/rclone (v1.58.1) never affects us.
set -euo pipefail

WORKSPACE_DIR="${WORKSPACE:-/workspace}"
BIN_DIR="${WORKSPACE_DIR}/.local/bin"
TARGET="${AITK_RCLONE_BIN:-${BIN_DIR}/rclone}"
FALLBACK="/usr/local/bin/rclone"

mkdir -p "$BIN_DIR"

arch="$(uname -m)"
case "$arch" in
    x86_64|amd64) rclone_arch="amd64" ;;
    aarch64|arm64) rclone_arch="arm64" ;;
    *) rclone_arch="amd64" ;;
esac

current_ver=""
if [[ -x "$TARGET" ]]; then
    current_ver="$("$TARGET" version 2>/dev/null | awk 'NR==1 {print $2}' || true)"
fi

latest_ver="$(curl -fsSL --connect-timeout 5 --max-time 10 https://downloads.rclone.org/version.txt 2>/dev/null | awk '{print $2}' || true)"

need_download=0
if [[ ! -x "$TARGET" ]]; then
    need_download=1
elif [[ -n "$latest_ver" && "$current_ver" != "$latest_ver" ]]; then
    need_download=1
fi

if [[ "$need_download" == "1" ]]; then
    tmp_dir="$(mktemp -d)"
    trap 'rm -rf "$tmp_dir"' EXIT
    url="https://downloads.rclone.org/rclone-current-linux-${rclone_arch}.zip"
    echo "[rclone-init] fetching latest rclone (${latest_ver:-current}) -> ${TARGET}"
    if curl -fsSL --connect-timeout 8 --max-time 45 "$url" -o "$tmp_dir/rclone.zip" \
        && unzip -qj "$tmp_dir/rclone.zip" "*/rclone" -d "$tmp_dir" \
        && [[ -f "$tmp_dir/rclone" ]]; then
        chmod 0755 "$tmp_dir/rclone"
        mv -f "$tmp_dir/rclone" "${TARGET}.tmp"
        mv -f "${TARGET}.tmp" "$TARGET"
    elif [[ ! -x "$TARGET" && -x "$FALLBACK" ]]; then
        echo "[rclone-init] download unreachable; seeding ${TARGET} from ${FALLBACK}"
        cp -f "$FALLBACK" "${TARGET}.tmp"
        chmod 0755 "${TARGET}.tmp"
        mv -f "${TARGET}.tmp" "$TARGET"
    else
        echo "[rclone-init] keeping existing ${TARGET} (${current_ver:-unknown})"
    fi
fi

if [[ ! -x "$TARGET" && -x "$FALLBACK" ]]; then
    cp -f "$FALLBACK" "${TARGET}.tmp"
    chmod 0755 "${TARGET}.tmp"
    mv -f "${TARGET}.tmp" "$TARGET"
fi

echo "[rclone-init] active binary: ${TARGET} ($("$TARGET" version 2>/dev/null | head -n 1 || echo unavailable))"
