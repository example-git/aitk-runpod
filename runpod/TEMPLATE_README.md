# AI Toolkit LoRA Trainer and Cloud Sync Hub CUDA 13

Single-port RunPod environment (`8080`) hosting **Ostris AI Toolkit** (Flux, Wan, Qwen, LTX, MiniMax, SDXL LoRA and fine-tuning trainer) alongside the **Workspace Hub** behind one shared password. No models are preloaded; Hugging Face downloads, datasets, configs, and training runs persist on `/workspace`.

## Ports

| Port | Label | Description |
| --- | --- | --- |
| `8080` (`http`) | **AI Toolkit and Workspace Hub** | Dashboard at `/`, AI Toolkit UI at `/dashboard`, Workspace Hub at `/hub/` |
| `22` (`tcp`) | **SSH** | Key-only SSH (`PUBLIC_KEY`) with `supervisorctl` service management |

## Authentication

One login covers the dashboard, AI Toolkit UI, and Workspace Hub:
1. Uses `ACCESS_PASSWORD` when set to a real value.
2. Otherwise falls back to RunPod's generated `JUPYTER_PASSWORD` (`startJupyter: true`).
3. Otherwise generates a random password on boot and prints it in the container logs alongside the proxy URL and SSH command.

## Environment Presets

Preset placeholders (`auto`, `none`, `default`, or unresolved `{{ RUNPOD_SECRET_... }}` macros) are automatically treated as blank on container startup.

| Variable | Preset | Purpose |
| --- | --- | --- |
| `ACCESS_PASSWORD` | `auto` | Shared login password (`auto` uses `JUPYTER_PASSWORD` or generates one) |
| `HF_TOKEN` | `none` | Hugging Face token (seeded into AI Toolkit settings + `HUGGING_FACE_HUB_TOKEN`) |
| `WANDB_API_KEY` | `none` | Weights & Biases API key for training run logging |
| `CIVITAI_API_TOKEN` | `none` | Civitai API token |
| `AITK_UPDATE` | `1` | `1` checks `AITK_REPO` @ `AITK_REF` on first start and pulls if the commit changed; `0` keeps the baked build |
| `AITK_REPO` | `https://github.com/ostris/ai-toolkit.git` | Git repository for AI Toolkit |
| `AITK_REF` | `main` | Branch, tag, or commit SHA |
| `AITK_GIT_USER` | `x-access-token` | Username for HTTPS token auth (`oauth2` for GitLab) |
| `AITK_GIT_TOKEN` | `none` | Personal access token for private AI Toolkit forks |

To bind RunPod account secrets at deploy time, replace `none` / `auto` with `{{ RUNPOD_SECRET_your_secret_name }}`.

## Workspace Hub (`/hub/`)

- **Files**: Browse `/workspace`, ranged file downloads, and zero-temp-disk streaming ZIP downloads of model/sample folders.
- **Datasets**: Upload or pick a `.zip` to auto-detect and disperse standard or edit/control datasets (role folders, suffixes/prefixes, pair folders, shared reference hardlinking, metadata tables, `.txt` + `_edit.txt` dual captions), plus flat portable dataset export to browser, `/workspace/exports`, or cloud remotes.
- **Remotes & Cloud Sync**: Browser-assisted OAuth setup for Google Drive, Dropbox, and Box (plus S3/R2, B2, SFTP, or raw `rclone.conf`) stored on `/workspace/.config/rclone/rclone.conf`, with background `rclone copy`/`sync` jobs.
- **Pod**: Copy-ready `ssh` and `rsync` commands and pod restart/stop controls.
