#!/bin/bash
set -e

# RunPod pod conventions: ref https://github.com/runpod/containers/blob/main/container-template/start.sh

AITK=/opt/aitk/aitk.py

setup_ssh() {
    echo "Setting up SSH..."
    mkdir -p ~/.ssh /run/sshd
    chmod 700 ~/.ssh
    touch ~/.ssh/authorized_keys
    chmod 600 ~/.ssh/authorized_keys
    if [[ -n "$PUBLIC_KEY" ]]; then
        while IFS= read -r key; do
            [[ -z "${key// /}" ]] && continue
            grep -qxF "$key" ~/.ssh/authorized_keys 2>/dev/null || echo "$key" >> ~/.ssh/authorized_keys
        done <<< "$PUBLIC_KEY"
    else
        echo "PUBLIC_KEY is empty: add an SSH key in RunPod settings, or keys in ~/.ssh/authorized_keys on the volume"
    fi
    ssh-keygen -A
    cat > /etc/ssh/sshd_config.d/aitk.conf <<'EOF'
PermitRootLogin prohibit-password
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
EOF
    /usr/sbin/sshd -t
    (
        while true; do
            /usr/sbin/sshd -D -e || true
            echo "sshd exited, restarting in 2s"
            sleep 2
        done
    ) &
    echo "SSH host keys:"
    for key in /etc/ssh/ssh_host_*_key.pub; do
        ssh-keygen -lf "$key"
    done
}

export_env_vars() {
    echo "Exporting environment variables..."
    : > /etc/rp_environment
    chmod 600 /etc/rp_environment
    while IFS='=' read -r name val; do
        [[ "$name" =~ ^(RUNPOD_|PATH$|_=$|HF_|AI_TOOLKIT_|RCLONE_CONFIG$|CUDA_VERSION$|PYTORCH_VERSION$|AITK_DIR$|WORKSPACE$) ]] || continue
        printf 'export %s=%q\n' "$name" "$val" >> /etc/rp_environment
    done < <(printenv)
    printf 'export PATH="%s/.venv/bin:$PATH"\n' "$AITK_DIR" >> /etc/rp_environment
    grep -qxF 'source /etc/rp_environment' ~/.bashrc 2>/dev/null || echo 'source /etc/rp_environment' >> ~/.bashrc
}

start_hub() {
    # one password for dashboard, toolkit and hub: ACCESS_PASSWORD, else RunPod's JUPYTER_PASSWORD, else random
    local password="${ACCESS_PASSWORD:-$JUPYTER_PASSWORD}" generated=0
    if [[ -z "$password" ]]; then
        password="$(openssl rand -base64 18 | tr -d '/+=')"
        generated=1
    fi
    unset ACCESS_PASSWORD JUPYTER_PASSWORD
    (
        export ACCESS_PASSWORD="$password" ACCESS_PASSWORD_GENERATED="$generated"
        export HUB_ROOT="${HUB_ROOT:-$WORKSPACE}" HUB_HOST=127.0.0.1 HUB_PORT=8686 HUB_BASE_PATH=/hub
        while true; do
            python3 -u /opt/hub/hub.py || true
            echo "workspace hub exited, restarting in 2s"
            sleep 2
        done
    ) &
}

start_nginx() {
    (
        while true; do
            nginx -g 'daemon off;' || true
            echo "nginx exited, restarting in 2s"
            sleep 2
        done
    ) &
}

echo "Pod Started"

# rclone remotes added on the hub's Remotes page live on the volume and survive restarts
export RCLONE_CONFIG="${RCLONE_CONFIG:-$WORKSPACE/.config/rclone/rclone.conf}"
mkdir -p "$WORKSPACE" "$HF_HOME" "$(dirname "$RCLONE_CONFIG")"
chmod 700 "$(dirname "$RCLONE_CONFIG")"
setup_ssh
export_env_vars

# dashboard and hub come up first so files are reachable while the toolkit updates
start_hub
start_nginx
# the pod-scoped API key is only needed by the hub's pod controls
unset RUNPOD_API_KEY

python3 "$AITK" link-workspace
python3 "$AITK" update
unset AITK_GIT_TOKEN AITK_GIT_USER
python3 "$AITK" link-workspace

echo "Starting AI Toolkit UI..."
exec python3 "$AITK" launch
