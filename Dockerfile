# syntax=docker/dockerfile:1
# RunPod-style AI Toolkit image. Self-contained: build context is this folder,
# the toolkit source is fetched from git. Use build.sh.
# Host requirement: NVIDIA driver >= 580 (CUDA 13).
FROM nvidia/cuda:13.0.3-runtime-ubuntu24.04

ENV DEBIAN_FRONTEND=noninteractive \
    TORCH_CUDA_ARCH_LIST="8.0 8.6 8.9 9.0 10.0 12.0" \
    HF_HOME=/workspace/.cache/huggingface \
    AITK_DIR=/app/ai-toolkit \
    WORKSPACE=/workspace

RUN apt-get update && apt-get install --no-install-recommends -y \
    git \
    curl \
    ca-certificates \
    build-essential \
    cmake \
    wget \
    python3.12 \
    python3-dev \
    python3-venv \
    ffmpeg \
    tmux \
    htop \
    nvtop \
    openssh-client \
    openssh-server \
    openssl \
    rsync \
    unzip \
    zip \
    fuse3 \
    nginx \
    supervisor \
    && rm -f /etc/nginx/sites-enabled/default \
    && mkdir -p /run/sshd \
    && chmod 0755 /run/sshd \
    && (id -u sshd >/dev/null 2>&1 || useradd --system --home-dir /run/sshd --no-create-home --shell /usr/sbin/nologin sshd) \
    && ln -s /usr/bin/python3 /usr/bin/python \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL https://deb.nodesource.com/setup_24.x -o /tmp/nodesource_setup.sh && \
    bash /tmp/nodesource_setup.sh && \
    apt-get install -y nodejs && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/* /tmp/nodesource_setup.sh

# Install rclone to /usr/local/bin/rclone as an offline fallback for /workspace/.local/bin/rclone.
# Note: do NOT name the build arg RCLONE_VERSION — rclone maps every RCLONE_<FLAG> env var to --<flag>
# and treats RCLONE_VERSION as the boolean --version flag.
ARG RCLONE_RELEASE=v1.76.0
ARG RUNPODCTL_VERSION=v3.1.1
RUN curl -fsSL "https://downloads.rclone.org/${RCLONE_RELEASE}/rclone-${RCLONE_RELEASE}-linux-amd64.zip" -o /tmp/rclone.zip && \
    unzip -qj /tmp/rclone.zip "*/rclone" -d /usr/local/bin && \
    chmod +x /usr/local/bin/rclone && \
    rm -f /tmp/rclone.zip && \
    curl -fsSL -o /usr/local/bin/runpodctl \
        "https://github.com/runpod/runpodctl/releases/download/${RUNPODCTL_VERSION}/runpodctl-linux-amd64" && \
    chmod +x /usr/local/bin/runpodctl && \
    /usr/local/bin/rclone version && /usr/local/bin/runpodctl version

COPY aitk.py /opt/aitk/aitk.py

ARG AITK_REPO=https://github.com/ostris/ai-toolkit.git
ARG AITK_REF=main
ARG AITK_GIT_USER=
# build.sh sets this to the current time so "latest main" is re-fetched every build
ARG CACHEBUST=0

RUN --mount=type=secret,id=aitk_git_token \
    echo "cache bust: ${CACHEBUST}" && \
    AITK_REPO="${AITK_REPO}" AITK_REF="${AITK_REF}" AITK_GIT_USER="${AITK_GIT_USER}" \
    python3 /opt/aitk/aitk.py fetch

# The checkout's own manager installs the venv (torch, requirements, accelerators),
# ffmpeg and UI deps. Use UV_NO_CACHE + PIP_NO_CACHE_DIR + npm cache clean so wheels
# are extracted once instead of duplicating 10+ GB on the build runner disk.
RUN UV_NO_CACHE=1 PIP_NO_CACHE_DIR=1 npm_config_cache=/tmp/npm-cache \
    python3 /opt/aitk/aitk.py install && \
    rm -rf /tmp/npm-cache /root/.cache/uv /root/.cache/pip /root/.npm

COPY hub.py dataset_import.py dataset_export.py remotes.py pod.py ensure_rclone.sh /opt/hub/
COPY nginx/aitk.conf /etc/nginx/conf.d/aitk.conf
COPY nginx/dashboard.html /opt/dashboard/index.html
COPY supervisord.conf /etc/supervisor/supervisord.conf
COPY start.sh /start.sh
RUN chmod +x /start.sh /opt/hub/ensure_rclone.sh && nginx -t

# 8080 dashboard (nginx: AI Toolkit UI + Workspace Hub behind one login), 22 SSH.
# The toolkit (8675) and hub (127.0.0.1:8686) are internal.
EXPOSE 8080 22

WORKDIR /workspace

CMD ["/start.sh"]
