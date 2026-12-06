#!/bin/bash
set -e

# RunPod pod conventions: ref https://github.com/runpod/containers/blob/main/container-template/start.sh

AITK=/opt/aitk/aitk.py

# Strip template preset placeholders and unresolved {{ RUNPOD_SECRET_... }} / ${{ ... }} macros
# so downstream services treat untouched fields as blank.
is_preset_blank() {
    local var="$1" val="${!1}"
    local trimmed="${val#"${val%%[![:space:]]*}"}"
    trimmed="${trimmed%"${trimmed##*[![:space:]]}"}"
    local low="${trimmed,,}"
    case "$low" in
        ""|"none"|"null"|"unset"|"<unset>"|"<optional>"|"<none>")
            return 0
            ;;
    esac
    if [[ "$trimmed" =~ ^\$?\{\{[[:space:]]*(RUNPOD_SECRET_)?[A-Za-z0-9_.\-]+[[:space:]]*\}\}$ ]]; then
        return 0
    fi
    case "$var:$low" in
        ACCESS_PASSWORD:auto|ACCESS_PASSWORD:random|ACCESS_PASSWORD:generate)
            return 0
            ;;
        AITK_REPO:default|AITK_REPO:https://github.com/ostris/ai-toolkit.git|AITK_REPO:https://github.com/ostris/ai-toolkit)
            return 0
            ;;
        AITK_REF:default|AITK_REF:main)
            return 0
            ;;
        AITK_GIT_USER:default|AITK_GIT_USER:x-access-token)
            return 0
            ;;
        AITK_GIT_TOKEN:ghp_*placeholder*|HF_TOKEN:hf_*placeholder*)
            return 0
            ;;
    esac
    return 1
}

normalize_preset_envs() {
    local var
    for var in ACCESS_PASSWORD AITK_REPO AITK_REF AITK_GIT_USER AITK_GIT_TOKEN HF_TOKEN HUGGING_FACE_HUB_TOKEN WANDB_API_KEY CIVITAI_API_TOKEN DATASETS_ROOT RCLONE_CONFIG; do
        if is_preset_blank "$var"; then
            unset "$var"
        fi
    done
    # Mirror HF_TOKEN <-> HUGGING_FACE_HUB_TOKEN when set
    if [[ -n "$HF_TOKEN" && -z "$HUGGING_FACE_HUB_TOKEN" ]]; then
        export HUGGING_FACE_HUB_TOKEN="$HF_TOKEN"
    elif [[ -n "$HUGGING_FACE_HUB_TOKEN" && -z "$HF_TOKEN" ]]; then
        export HF_TOKEN="$HUGGING_FACE_HUB_TOKEN"
    fi
}

setup_ssh() {
    echo "Setting up SSH..."
    mkdir -p ~/.ssh /run/sshd
    chmod 700 ~/.ssh
    chmod 0755 /run/sshd
    if ! id -u sshd >/dev/null 2>&1; then
        useradd --system --home-dir /run/sshd --no-create-home --shell /usr/sbin/nologin sshd
    fi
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
        [[ "$name" =~ ^(RUNPOD_|PATH$|_=$|HF_|HUGGING_FACE_HUB_TOKEN$|WANDB_|CIVITAI_|AI_TOOLKIT_|RCLONE_CONFIG$|AITK_RCLONE_BIN$|CUDA_VERSION$|PYTORCH_VERSION$|AITK_DIR$|WORKSPACE$) ]] || continue
        printf 'export %s=%q\n' "$name" "$val" >> /etc/rp_environment
    done < <(printenv)
    printf 'export PATH="%s/.local/bin:%s/.venv/bin:$PATH"\n' "$WORKSPACE" "$AITK_DIR" >> /etc/rp_environment
    grep -qxF 'source /etc/rp_environment' ~/.bashrc 2>/dev/null || echo 'source /etc/rp_environment' >> ~/.bashrc
}

setup_hub_env() {
    # one password for dashboard, toolkit and hub: ACCESS_PASSWORD, else RunPod's JUPYTER_PASSWORD, else random
    local password="${ACCESS_PASSWORD:-$JUPYTER_PASSWORD}" generated=0
    if [[ -z "$password" ]]; then
        password="$(openssl rand -base64 18 | tr -d '/+=')"
        generated=1
    fi
    unset JUPYTER_PASSWORD
    export ACCESS_PASSWORD="$password" ACCESS_PASSWORD_GENERATED="$generated"
    export HUB_ROOT="${HUB_ROOT:-$WORKSPACE}" HUB_HOST=127.0.0.1 HUB_PORT=8686 HUB_BASE_PATH=/hub
}

echo "Pod Started"

if [[ -f "${WORKSPACE:-/workspace}/.config/aitk-workspace/env.sh" ]]; then
    # shellcheck disable=SC1091
    source "${WORKSPACE:-/workspace}/.config/aitk-workspace/env.sh"
fi

normalize_preset_envs

# rclone remotes and the rclone binary itself live on /workspace so RunPod's
# host /usr/bin/rclone v1.58 bind-mount overwrite never touches us
export RCLONE_CONFIG="${RCLONE_CONFIG:-$WORKSPACE/.config/rclone/rclone.conf}"
export AITK_RCLONE_BIN="${AITK_RCLONE_BIN:-$WORKSPACE/.local/bin/rclone}"
export PATH="$WORKSPACE/.local/bin:$PATH"
mkdir -p "$WORKSPACE" "$WORKSPACE/.local/bin" "$HF_HOME" "$(dirname "$RCLONE_CONFIG")"
chmod 700 "$(dirname "$RCLONE_CONFIG")"

/opt/hub/ensure_rclone.sh

setup_ssh
export_env_vars
setup_hub_env

# link persistent workspace directories immediately so the hub sees them while aitk updates on first start
python3 "$AITK" link-workspace

# Create seekable log files for supervisorctl tail AND stream them to container stdout
# so RunPod's web console log viewer still receives realtime output.
mkdir -p /var/log/supervisor
touch /var/log/supervisor/{sshd,hub,nginx,aitk-init,aitk}.log
tail -qF -n +1 \
    /var/log/supervisor/sshd.log \
    /var/log/supervisor/hub.log \
    /var/log/supervisor/nginx.log \
    /var/log/supervisor/aitk-init.log \
    /var/log/supervisor/aitk.log >&1 &

echo "Starting supervisord (sshd, hub, nginx, aitk)..."
exec /usr/bin/supervisord -c /etc/supervisor/supervisord.conf
