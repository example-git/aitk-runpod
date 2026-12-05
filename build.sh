#!/usr/bin/env bash
# Build the RunPod image on the linux build host. Works from any location;
# this folder is the whole build context.
#
#   IMAGE=you/aitoolkit-runpod:latest PUSH=1 ./build.sh
#   AITK_REPO=https://github.com/you/ai-toolkit.git AITK_REF=my-branch AITK_GIT_TOKEN=ghp_... ./build.sh
#
# AITK_GIT_TOKEN is passed as a build secret and never stored in the image.
set -euo pipefail

cd "$(dirname "$0")"

IMAGE="${IMAGE:-aitoolkit-runpod:latest}"
PLATFORM="${PLATFORM:-linux/amd64}"

args=(
    --platform "$PLATFORM"
    --build-arg "CACHEBUST=$(date +%s)"
    -t "$IMAGE"
)
[[ -n "${AITK_REPO:-}" ]] && args+=(--build-arg "AITK_REPO=$AITK_REPO")
[[ -n "${AITK_REF:-}" ]] && args+=(--build-arg "AITK_REF=$AITK_REF")
[[ -n "${AITK_GIT_USER:-}" ]] && args+=(--build-arg "AITK_GIT_USER=$AITK_GIT_USER")
[[ -n "${AITK_GIT_TOKEN:-}" ]] && args+=(--secret "id=aitk_git_token,env=AITK_GIT_TOKEN")

DOCKER_BUILDKIT=1 docker build "${args[@]}" .

if [[ "${PUSH:-0}" == "1" ]]; then
    docker push "$IMAGE"
fi

echo "Built $IMAGE"
