#!/bin/bash
set -e

# RunPod pod conventions: ref https://github.com/runpod/containers/blob/main/container-template/start.sh

AITK=/opt/aitk/aitk.py

setup_ssh() {
    if [[ $PUBLIC_KEY ]]; then
        echo "Setting up SSH..."
        mkdir -p ~/.ssh
        echo "$PUBLIC_KEY" >> ~/.ssh/authorized_keys
        chmod 700 -R ~/.ssh
        ssh-keygen -A
        service ssh start
        echo "SSH host keys:"
        for key in /etc/ssh/*.pub; do
            ssh-keygen -lf "$key"
        done
    fi
}

export_env_vars() {
    echo "Exporting environment variables..."
    printenv | grep -E '^RUNPOD_|^PATH=|^_=|^HF_|^AI_TOOLKIT_' | awk -F = '{ print "export " $1 "=\"" $2 "\"" }' >> /etc/rp_environment
    echo "export PATH=\"$AITK_DIR/.venv/bin:\$PATH\"" >> /etc/rp_environment
    echo 'source /etc/rp_environment' >> ~/.bashrc
}

setup_rclone() {
    if [[ -n "$RCLONE_CONF_B64" ]]; then
        local conf="${RCLONE_CONFIG:-$HOME/.config/rclone/rclone.conf}"
        mkdir -p "$(dirname "$conf")"
        echo "$RCLONE_CONF_B64" | base64 -d > "$conf"
        chmod 600 "$conf"
        echo "rclone config written to $conf"
    fi
    unset RCLONE_CONF_B64
}

start_file_server() {
    local password="$FILES_PASSWORD" generated=0
    if [[ -z "$password" ]]; then
        password="$(openssl rand -base64 18 | tr -d '/+=')"
        generated=1
    fi
    unset FILES_PASSWORD
    (
        export FILES_PASSWORD="$password" FILES_PASSWORD_GENERATED="$generated"
        while true; do
            FILES_ROOT="${FILES_ROOT:-$WORKSPACE}" python3 -u /opt/fileserver/fileserver.py || true
            echo "file server exited, restarting in 2s"
            sleep 2
        done
    ) &
}

echo "Pod Started"

mkdir -p "$WORKSPACE" "$HF_HOME"
setup_ssh
export_env_vars

python3 "$AITK" update
unset AITK_GIT_TOKEN AITK_GIT_USER

python3 "$AITK" link-workspace
setup_rclone
start_file_server

echo "Starting AI Toolkit UI..."
exec python3 "$AITK" launch
