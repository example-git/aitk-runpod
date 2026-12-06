# aitk-runpod

RunPod CUDA 13 container for [Ostris AI Toolkit](https://github.com/ostris/ai-toolkit) paired with **AI-Toolkit Workspace** — a lightweight file, dataset, run, and cloud-sync layer served behind one port (`8080`) and one shared login.

No models are baked into the image, and AI Toolkit is fetched from Git so you can track upstream `main` or point the container at any branch, tag, commit, or fork without rebuilding.

| Path | Service |
| --- | --- |
| `/` | **AI-Toolkit Workspace** — persistent top bar over AI Toolkit with live GPU / training job status, Quick Sync, and Pod Info |
| `/dashboard`, `/jobs`, ... | Unmodified upstream **AI Toolkit** UI |
| `/hub/` | **Runs**, **Datasets**, **Files**, and **Sync & Status** |

## What AI-Toolkit Workspace Adds

- **Persistent navigation & live job bar**: Switch between AI Toolkit, Runs, Datasets, Files, and Sync & Status without losing your place in AI Toolkit. The header shows your GPU when idle and switches to a live step / `elapsed / ETA` / loss pill while training.
- **Smart dataset import & portable export**: Upload or select `.zip` archives (standard or edit/control datasets with role folders, suffixes/prefixes, pair folders, shared references, JSONL/CSV metadata, and `.txt` / `_edit.txt` captions) and unpack them into AI Toolkit's stem-paired sibling folders. Export any dataset back to a flat portable `.zip` to your browser, `/workspace/exports`, or a cloud remote.
- **Runs browser**: View step-grouped sample galleries, download individual `.safetensors` checkpoints or streamed folder ZIPs, and back up checkpoints + samples + configs to cloud storage without optimizer state or active DB journals.
- **Cloud sync (`rclone`)**: Browser-assisted OAuth for Google Drive, Dropbox, and Box plus S3/R2, Backblaze B2, and SFTP. Export and import `rclone.conf` to reuse cloud authorizations across pods.
- **File browser & caption editor**: Browse `/workspace`, edit captions and YAML configs in place, step through images with their captions, inspect folder sizes, and clean caches.
- **Pod Info & Environment Configuration**: Copy-ready `ssh` and `rsync` commands, volume usage breakdown, persistent environment overrides (`/workspace/.config/aitk-workspace/env.json`), and pod restart/stop controls.

## Image

Prebuilt images are published to `ghcr.io/example-git/aitk-runpod:latest` by `.github/workflows/docker.yml` on pushes to `main` and `v*` tags. *Run workflow* also accepts custom `aitk_repo` / `aitk_ref` inputs.

Host requirement: NVIDIA driver `>= 580` (CUDA 13).

To build locally on a Linux host with Docker BuildKit:

```bash
IMAGE=you/aitk-runpod:latest PUSH=1 ./build.sh
AITK_REPO=https://github.com/you/ai-toolkit.git AITK_REF=my-branch ./build.sh
```

Build variables: `IMAGE`, `PUSH`, `PLATFORM` (default `linux/amd64`), `AITK_REPO`, `AITK_REF`, `AITK_GIT_USER`, `AITK_GIT_TOKEN` (passed as a BuildKit secret, not stored in the image).

## Access

One password protects the workspace, AI Toolkit UI, and hub:
1. `ACCESS_PASSWORD` when set to a real value (not `auto`).
2. Otherwise RunPod's generated `JUPYTER_PASSWORD`.
3. Otherwise a random password generated on boot and printed in the container logs alongside the proxy URL (`https://<pod>-8080.proxy.runpod.net`) and SSH command.

AI Toolkit listens on `127.0.0.1:8675` and the hub on `127.0.0.1:8686` behind nginx; only ports `8080/http` and `22/tcp` are exposed.

## Environment Variables

Preset placeholders (`auto`, `none`, `default`, or unresolved `{{ RUNPOD_SECRET_... }}` macros) are treated as unset on startup.

| Variable | Default / Preset | Effect |
| --- | --- | --- |
| `ACCESS_PASSWORD` | `auto` | Shared web password (see Access) |
| `HF_TOKEN` | `none` | Hugging Face token (seeded into AI Toolkit settings and `HUGGING_FACE_HUB_TOKEN`) |
| `WANDB_API_KEY` | `none` | Weights & Biases API key |
| `CIVITAI_API_TOKEN` | `none` | Civitai API token |
| `AITK_UPDATE` | `1` | `1` checks `AITK_REPO` @ `AITK_REF` on start and updates when upstream changed; `0` keeps the baked commit |
| `AITK_REPO` | `https://github.com/ostris/ai-toolkit.git` | AI Toolkit Git repository URL |
| `AITK_REF` | `main` | Branch, tag, or commit SHA |
| `AITK_GIT_USER` | `x-access-token` | HTTPS Git username for private forks (`oauth2` for GitLab) |
| `AITK_GIT_TOKEN` | `none` | Personal access token for private forks (unset after update) |
| `DATASETS_ROOT` | AI Toolkit `DATASETS_FOLDER` | Dataset import destination (defaults to `<toolkit>/datasets`) |
| `RCLONE_CONFIG` | `/workspace/.config/rclone/rclone.conf` | rclone configuration path |

## Persistence

On startup, AI Toolkit's `output`, `datasets`, `data`, `models`, `config`, and `aitk_db.db` are linked into `/workspace/ai-toolkit/`. Hugging Face caches live in `/workspace/.cache/huggingface`, rclone remotes in `/workspace/.config/rclone/rclone.conf`, and saved environment overrides in `/workspace/.config/aitk-workspace/env.json`.

## RunPod Template

`runpod/template.json` and `runpod/TEMPLATE_README.md` define the public **AI Toolkit LoRA Trainer and Cloud Sync Hub CUDA 13** template (`80 GB` container disk, `200 GB` `/workspace` volume, ports `8080/http` and `22/tcp`, CUDA `>= 13.0`).

```bash
python3 runpod/sync_template.py --dry-run   # preview payload
python3 runpod/sync_template.py             # sync template via RunPod API
```

## Repository Layout

- `Dockerfile` — CUDA 13 image definition
- `build.sh` — local Docker BuildKit build/push wrapper
- `aitk.py` — fetch, install, update, workspace-link, and launch AI Toolkit
- `start.sh` — container entrypoint and environment bootstrap
- `hub.py` — AI-Toolkit Workspace backend (Python stdlib only)
- `dataset_import.py` / `dataset_export.py` — smart dataset `.zip` importer and portable exporter
- `remotes.py` — `rclone` configuration and browser-assisted OAuth
- `pod.py` — RunPod metadata, storage breakdown, and pod controls
- `nginx/aitk.conf`, `nginx/dashboard.html` — unified reverse proxy and workspace shell
- `runpod/template.json`, `runpod/TEMPLATE_README.md`, `runpod/sync_template.py` — RunPod template definition and sync script
- `.github/workflows/docker.yml` — GHCR image build and publish workflow
