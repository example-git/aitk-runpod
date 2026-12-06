# AI Toolkit LoRA Trainer and Cloud Sync Hub CUDA 13

RunPod training workspace for **[Ostris AI Toolkit](https://github.com/ostris/ai-toolkit)** (Flux, Wan, Qwen, LTX, MiniMax, SDXL LoRA & fine-tuning) paired with **AI-Toolkit Workspace** on a single port (`8080`) behind one shared login. Built on CUDA 13 with **no preloaded models** so pulls stay fast and you only download the checkpoints your job uses.

---

## How This Differs from Standard Standalone AI Toolkit

| Area | Standalone AI Toolkit | This Container (`AI-Toolkit Workspace`) |
| --- | --- | --- |
| **Upstream UI** | Standalone web app on port `8675` | **Unmodified upstream AI Toolkit** embedded inside a persistent top bar (`AI Toolkit`, `Runs`, `Datasets`, `Files`, `Sync & Status`) that keeps your place while switching tabs |
| **Live Job Bar** | Visible only on AI Toolkit's job screen | Persistent header pill showing GPU when idle and live job step, `elapsed / ETA`, and loss across every tab (click to jump straight to the job) |
| **Datasets** | Expects manually split folder trees with stem-matched siblings | **Smart ZIP Importer & Portable Exporter**: drop in standard or edit/control `.zip` archives (role folders, suffixes/prefixes, pair folders, shared reference images, JSONL/CSV metadata, `.txt` + `_edit.txt` captions) and auto-organize into AI Toolkit's exact stem-paired folders |
| **Runs & Checkpoints** | Manual SSH/SCP or full-folder downloads | **Runs browser** with step-grouped sample galleries, individual `.safetensors` downloads, zero-temp-disk streaming ZIPs, and clean checkpoint + samples + config cloud backups (skipping optimizer state and active DB journals) |
| **Cloud Sync (`rclone`)** | Manual CLI setup per pod | Built-in **Google Drive, Dropbox, Box** browser OAuth, S3/R2, B2, and SFTP setup, background `rclone` jobs with live toast progress, plus one-click **`rclone.conf` export/import** to reuse cloud auth across pods |
| **Files & Captions** | External editor or basic dataset view | Full `/workspace` **File Browser** with fullscreen image/caption stepping, in-place text/YAML/caption editing, folder size breakdown, and cache cleanup |
| ** Toolkit Version & Env** | Pinned to whatever image tag was built | **Git-selectable AI Toolkit** (`AITK_REPO` / `AITK_REF`, public or private fork) plus an in-UI **Environment Configuration** modal saved to `/workspace` |

---

## Quick Start

1. **Deploy the Pod**
   - Attach a **Network Volume** at `/workspace` (or rely on the default persistent `/workspace` mount) so downloaded models, datasets, `rclone.conf`, and checkpoints survive pod stops.
   - Optional: set `HF_TOKEN` (for gated Hugging Face repos) and `ACCESS_PASSWORD` (or leave `auto`).
2. **Sign In (`8080` — AI Toolkit and Workspace Hub)**
   - Click **Connect → HTTP Service (`8080`)**.
   - Log in once for both AI Toolkit and AI-Toolkit Workspace:
     1. Your `ACCESS_PASSWORD` if you set one (instead of `auto`).
     2. Otherwise RunPod's pod `JUPYTER_PASSWORD` (shown in RunPod's Connect menu).
     3. Otherwise the generated password printed in the container startup logs alongside the URL and SSH command.
3. **Bring In Datasets (or Cloud Remotes)**
   - **Direct upload**: Open **Datasets**, upload your `.zip`, preview detected targets/controls/masks and caption type (`.txt` vs `_edit.txt`), and click **Import**, then click **Open in AI Toolkit**.
   - **Cloud sync**: Click **⇄ Quick Sync → Remotes** (or **Sync & Status**) to connect Google Drive / Dropbox / S3 / B2 — or **Import `rclone.conf`** from an earlier pod — and pull datasets or prior runs into `/workspace`.
4. **Train in AI Toolkit**
   - Switch to the **AI Toolkit** tab (already open by default). Create and start your training job exactly as in upstream AI Toolkit; models download on demand into `/workspace/ai-toolkit/models` and `/workspace/.cache/huggingface`.
   - Watch live step progress, runtime, and ETA from the top bar while inspecting files or setting up cloud sync.
5. **Inspect, Download, or Back Up Results**
   - Open **Runs** to view sample images grouped by step, download specific `.safetensors` weights, or push **Checkpoints + Samples + Config** directly to your cloud remote before stopping the pod from **Pod Info ▾**.

---

## Workspace Navigation & Menus

- **AI Toolkit**: Full upstream Ostris AI Toolkit UI (`/dashboard`, `/jobs`, datasets, settings). Navigating to other workspace tabs keeps your current AI Toolkit page open in place.
- **Runs**: Inspect every training output folder, compare step samples in a navigable lightbox, download single checkpoints or streamed folder ZIPs, or push clean run backups to cloud storage.
- **Datasets**: Preview target/control/mask stem pairings, import messy or structured `.zip` archives into AI Toolkit-compatible sibling folders (`<name>`, `<name>_control`, `<name>_mask`), push paired edit datasets together, or export portable flat `.zip` archives to browser, `/workspace/exports`, or cloud remotes.
- **Files**: Compact `/workspace` browser with filtering, sorting, direct file uploads, fullscreen image + caption editor (step through images while editing captions or YAML configs), and cleanup actions.
- **Sync & Status**: Configure `rclone` remotes (browser-assisted OAuth for Drive/Dropbox/Box, S3/R2, B2, SFTP, or `rclone.conf` import/export) and monitor or cancel background transfer jobs.
- **⇄ Quick Sync ▾**: One-click cloud backup/pull presets and `rclone.conf` export from any tab.
- **Pod Info ▾**: Storage breakdown (distinguishing pod/volume usage), copy-ready `ssh` and `rsync` commands, **Environment Configuration** editor (masked credentials persisted to `/workspace/.config/aitk-workspace/env.json`), and container restart / pod stop controls.

---

## Persistent Layout on `/workspace`

Everything important is symlinked onto `/workspace` on boot so nothing is lost inside the container overlay:

| Path | Contents |
| --- | --- |
| `/workspace/ai-toolkit/output` | Training runs, `.safetensors` checkpoints, step samples, logs, and job configs |
| `/workspace/ai-toolkit/datasets` | Imported and manual datasets (`<name>`, `<name>_control*`, `<name>_mask`) |
| `/workspace/ai-toolkit/models` & `/workspace/.cache/huggingface` | Downloaded diffusion models, VAEs, text encoders, and adapters |
| `/workspace/ai-toolkit/aitk_db.db` | AI Toolkit SQLite database (jobs, queue, UI settings) |
| `/workspace/.config/rclone/rclone.conf` | Cloud remote credentials |
| `/workspace/.config/aitk-workspace/env.json` | Saved Environment Configuration overrides |

---

## Ports

| Port | Label | Description |
| --- | --- | --- |
| `8080` (`http`) | **AI Toolkit and Workspace Hub** | Unified entry point for AI-Toolkit Workspace (`/`), AI Toolkit UI (`/dashboard`), and Hub views (`/hub/`) |
| `22` (`tcp`) | **SSH** | Key-based SSH (`PUBLIC_KEY`) with AI Toolkit's Python venv on `PATH` and `supervisorctl` (`aitk`, `hub`, `nginx`, `sshd`) |

---

## Template Environment Variables

Preset placeholders (`auto`, `none`, `default`, or unresolved `{{ RUNPOD_SECRET_... }}` macros) are treated as unset on startup so you can deploy immediately without clearing unused fields. To bind RunPod Secrets, replace a preset with `{{ RUNPOD_SECRET_your_secret_name }}`.

| Variable | Preset | Purpose |
| --- | --- | --- |
| `ACCESS_PASSWORD` | `auto` | Shared web password (`auto` uses `JUPYTER_PASSWORD` or generates one in container logs) |
| `HF_TOKEN` | `none` | Hugging Face token (seeded into AI Toolkit settings and `HUGGING_FACE_HUB_TOKEN`) |
| `WANDB_API_KEY` | `none` | Weights & Biases API key for training telemetry |
| `CIVITAI_API_TOKEN` | `none` | Civitai API token |
| `AITK_UPDATE` | `1` | `1` checks `AITK_REPO` @ `AITK_REF` on start and updates when upstream changed; `0` keeps the baked commit |
| `AITK_REPO` | `https://github.com/ostris/ai-toolkit.git` | AI Toolkit Git repository URL (supports custom or private forks) |
| `AITK_REF` | `main` | Branch, tag, or commit SHA to check out |
| `AITK_GIT_USER` | `x-access-token` | HTTPS Git username for private forks (`x-access-token` for GitHub, `oauth2` for GitLab) |
| `AITK_GIT_TOKEN` | `none` | Personal access token for private AI Toolkit forks (cleared from runtime env after update) |
