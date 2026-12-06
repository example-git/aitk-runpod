# aitk-runpod

RunPod container for [AI Toolkit](https://github.com/ostris/ai-toolkit) that fetches the toolkit from git instead of living inside a fork. No models are baked in.

Everything is served from one port behind nginx and one shared password:

| path | service |
|------|---------|
| `/` | dashboard: links, GPU/disk status, pod info, recent hub jobs |
| `/dashboard`, `/jobs`, ... | AI Toolkit UI |
| `/hub/` | **Workspace Hub**: Files, Datasets, Cloud sync, Remotes, Pod |

## Image

Published to `ghcr.io/example-git/aitk-runpod` by `.github/workflows/docker.yml` on every push to `main` (`latest`, `sha-<commit>`) and on `v*` tags (`<version>`, `<major>.<minor>`). *Run workflow* accepts an AI Toolkit repo/ref to bake in; the optional `AITK_GIT_TOKEN` repository secret is passed as a build secret for private toolkit repos.

The repository is private, so the package starts private: make it public once under the package's *Package settings → Change visibility*. Later pushes keep that visibility.

Local build on a linux host with Docker BuildKit:

```
IMAGE=you/aitoolkit-runpod:latest PUSH=1 ./build.sh
AITK_REPO=https://github.com/you/ai-toolkit.git AITK_REF=my-branch AITK_GIT_TOKEN=ghp_xxx ./build.sh
```

Build variables: `IMAGE`, `PUSH`, `PLATFORM` (default `linux/amd64`), `AITK_REPO`, `AITK_REF`, `AITK_GIT_USER`, `AITK_GIT_TOKEN` (build secret, not stored in the image).

The toolkit's own `manager/` installs the venv, torch, requirements, accelerators, ffmpeg and UI deps, so dependency pins follow the fetched commit.

## RunPod template

`runpod/template.json` defines the **AI Toolkit LoRA Trainer and Cloud Sync Hub CUDA 13** pod template: 80 GB container disk, 200 GB volume at `/workspace`, ports `8080/http` (`AI Toolkit and Workspace Hub`) and `22/tcp` (`SSH`), non-blank preset defaults (`auto` / `none`, which the container treats as unset), SSH keys injected, and `allowedCudaVersions` filled with every RunPod pod CUDA version >= `minCudaVersion` (13.0, needed by the cu130 wheels).

```
python3 runpod/sync_template.py               # full sync when RUNPOD_GRAPHQL_KEY is in .env, else REST v2 fields only
python3 runpod/sync_template.py --rest-only   # force REST v2 PATCH only (preserves existing port labels & readme)
python3 runpod/sync_template.py --dry-run     # print the request body
```

Without `RUNPOD_GRAPHQL_KEY` (e.g. on a CI runner with only a scoped `templates:write` REST key), `sync_template.py` strictly uses the normal `PATCH /v2/templates/{id}` path to update REST fields without touching GraphQL or clearing existing port labels/README.

## Access

One password protects the dashboard, the AI Toolkit UI and the hub: `ACCESS_PASSWORD`, else RunPod's generated `JUPYTER_PASSWORD` (the template sets `startJupyter` so RunPod creates one), else a random one. Unless set explicitly it is printed in the container log with the dashboard URL (`https://<pod>-8080.proxy.runpod.net`) and the SSH command. nginx checks the hub's session cookie on every request (`auth_request`), so one login covers everything; sessions live in memory and end with the container.

The toolkit itself still listens on 8675 inside the container and the hub on 127.0.0.1:8686; only 8080 and 22 are published.

Host requirement: NVIDIA driver >= 580 (CUDA 13).

## Environment

| variable | effect |
|----------|--------|
| `ACCESS_PASSWORD` | shared password (see Access) |
| `AITK_REPO` / `AITK_REF` | switch the toolkit source on start (default: what the image was built with) |
| `AITK_UPDATE` | `1` (default) re-fetch the ref on start; `0` keep the baked commit unless `AITK_REPO`/`AITK_REF` override it |
| `AITK_GIT_TOKEN` / `AITK_GIT_USER` | https credentials for private repos; user defaults to `x-access-token` (GitHub), use `oauth2` for GitLab. Unset after the update step |
| `DATASETS_ROOT` | dataset import destination (default: the toolkit's `DATASETS_FOLDER` setting, else `<toolkit>/datasets`) |
| `RCLONE_CONFIG` | rclone config (default `/workspace/.config/rclone/rclone.conf`) |
| `AI_TOOLKIT_AUTH` | the toolkit's own extra login, independent of `ACCESS_PASSWORD`; leave unset |

RunPod-provided variables and where they are used:

| variable | use |
|----------|-----|
| `RUNPOD_POD_ID` | dashboard URL in the log, dashboard header, Pod page, pod controls |
| `RUNPOD_PUBLIC_IP`, `RUNPOD_TCP_PORT_22` (and other `RUNPOD_TCP_PORT_*`) | ready-to-copy `ssh` and `rsync` commands (pull runs, push datasets) on the dashboard, Pod page and log |
| `RUNPOD_GPU_COUNT`, `RUNPOD_CPU_COUNT`, `RUNPOD_DC_ID`, `RUNPOD_POD_HOSTNAME` | dashboard and Pod page |
| `RUNPOD_VOLUME_ID` | shows the network volume, or warns that `/workspace` is deleted with the pod |
| `RUNPOD_API_KEY` | pod-scoped key used by the Pod page's *Restart container* / *Stop pod*; kept only in the hub's environment |
| `PUBLIC_KEY` | SSH authorized keys |
| `JUPYTER_PASSWORD` | shared-password fallback |
| `CUDA_VERSION`, `PYTORCH_VERSION` | shown on the Pod page (PyTorch read from the toolkit venv first) |

All `RUNPOD_*`, `HF_*`, `CUDA_VERSION`, `PYTORCH_VERSION` and `RCLONE_CONFIG` are written to `/etc/rp_environment` for SSH sessions, which also get the toolkit venv on `PATH`.

## Persistence

On start the toolkit's `output`, `datasets`, `data`, `models`, `config` and `aitk_db.db` are moved to `/workspace/ai-toolkit/` and symlinked back. Hugging Face downloads go to `/workspace/.cache/huggingface`, rclone remotes to `/workspace/.config/rclone/`.

## Workspace Hub

- **Files**: browse `/workspace`, ranged downloads, streamed zip of any folder.
- **Cloud sync**: rclone copy/sync of any folder to or from a remote, as background jobs with logs.
- **Remotes**:
  - Google Drive, Dropbox, Box sign-in entirely in the browser: the pod runs `rclone authorize`, the hub hands over the provider's sign-in link, and the address the browser lands on afterwards (`http://127.0.0.1:53682/?...`, which fails to load) is pasted back and replayed inside the pod. Optional own OAuth client ID/secret (rclone's shared Google client is being rate limited).
  - S3-compatible (AWS, R2, Wasabi, other), Backblaze B2, SFTP (password obscured with `rclone obscure`, or a PEM key).
  - Token paste from `rclone authorize` on another machine, and a full `rclone.conf` editor.
  - Every save is followed by a test listing; remotes can be tested and deleted.
- **Pod**: RunPod details, SSH/rsync commands, restart or stop the pod.

RunPod pods have no FUSE, so use copy/sync there; `rclone mount` works on hosts that pass `--device /dev/fuse --cap-add SYS_ADMIN`.

## Dataset import

**Datasets** page (or *import dataset* next to any `.zip` in the file browser): upload or pick a zip, review the plan, then import. Nothing is written until the import is confirmed; extraction goes to a staging folder inside the datasets root and is moved into place at the end. Uploaded zips are kept in `/workspace/.uploads/` until imported, then deleted.

AI Toolkit matches control images, masks and captions to targets by **exact file stem**, and control datasets are separate top-level folders (a control folder nested inside the target folder would be trained as targets). The importer therefore writes:

| folder | contents |
|--------|----------|
| `<name>/` | targets + `<stem>.txt` captions (+ `default.txt`) |
| `<name>_control/` | controls, single-control models |
| `<name>_control_1..N/` | one folder per slot, multi-control models (the job UI offers 3) |
| `<name>_mask/` | masks, when present (set `mask_path` in YAML) |

Files are flattened and renamed to collision-free stems; captions are normalized to `.txt`. Repeated copies of the same file (same name and content, e.g. hardlinked category views) are imported once. Metadata columns that name no file in the zip (e.g. a `source_path` provenance column) are ignored.

**Standard** zips: every image/video/audio file, with captions from a same-stem `.txt`/`.caption`, a `captions/` folder, or a `metadata.jsonl`/`.csv` (`file_name` + `text`/`caption`/`prompt`).

**Edit** zips are detected from any mix of:

| layout | example |
|--------|---------|
| role folders | `control/001.png` + `target/001.png`; `control_2/` etc. for extra slots |
| suffixes | `001_control.png` + `001.png` or `001_target.png` |
| prefixes | `input_0001.png` + `output_0001.png` (+ `prompt_0001.txt`) |
| pair folders | `p1/input.png` + `p1/output.png` + `p1/prompt.txt`; `control_1.png`, `control_2.png` for multi |
| suffixed folders | `foo/001.png` + `foo_control/001.png` (ai-toolkit's own layout re-zipped) |
| shared reference | one `ref.jpg` / `reference/face.png` / `control.png` with no matching target, used by every target |
| metadata | `.jsonl`/`.csv`/`.json` with target (`edited_image`, `output`, `image`, ...), control (`input_image`, `control_N`, `conditioning_image`, ...) and caption (`prompt`, `text`, ... / `edit_prompt`, `instruction`, ...) columns |

**Shared reference**: ai-toolkit pairs controls by stem and has no single-control-for-all option, so the reference is extracted once and hardlinked as `<name>_control/<stem>.<ext>` for every target (no extra disk). Several references (`ref_1.jpg`, `ref_2.jpg`) become control slots 1..N. Forcing *standard* leaves the reference out.

**Caption variants**: plain (`<stem>.txt`) and edit (`<stem>_edit.txt`, `<stem>_instruction.txt`, `<stem>.edit.txt`, `instructions/` folders, `edit_prompt` columns). The selected variant (auto: edit for edit datasets, plain otherwise) is written as `<stem>.txt`; the other is kept as `<stem>.<variant>.txt` and `default.<variant>.txt`. Train on it by setting the job's Caption Extension to `edit.txt` or `plain.txt`.

Control words: control, ctrl, input, source, src, original, before, reference, ref, cond, conditioning, start, identity. Target words: target, output, edited, after, result, gt, end (folders also accept images). An unlabelled file next to a labelled one with the same stem fills the missing side. Target-side captions win over control-side ones. The preview offers: forcing standard/edit, swapping target and control, keeping targets that have no control, and merging into existing folders.

## Dataset export

*export* next to a dataset on the **Datasets** page builds a flat zip that imports straight back:

| file | from |
|------|------|
| `<stem>.<ext>` | targets |
| `<stem>.txt` / `<stem>_edit.txt` | plain / edit captions (`.txt` beside a `.plain.txt` is read as the edit caption) |
| `default.txt` / `default_edit.txt` | folder default captions |
| `ref.<ext>`, `ref_N.<ext>` | a control slot whose file is identical for every target (hardlink or same bytes) |
| `control/`, `control_N/` | per-target controls otherwise |
| `mask/` | masks |

Control and mask folders default to the `<name>_control*` and `<name>_mask` siblings and can be changed. Destinations: browser download (streamed), `/workspace/exports/`, or an rclone remote (Google Drive, Dropbox, ...). The remote is checked with a listing first, the zip is staged in `/workspace/.exports/` and removed after upload. Remotes are managed on **Remotes**.

## Files

- `Dockerfile` — image; build context is this folder
- `build.sh` — build/push wrapper
- `aitk.py` — fetch / install / update / link-workspace / launch for the toolkit checkout
- `start.sh` — container entrypoint
- `hub.py` — Workspace Hub (stdlib only)
- `remotes.py` — rclone config editing and in-browser OAuth
- `pod.py` — RunPod environment and pod actions
- `nginx/aitk.conf`, `nginx/dashboard.html` — single entry point and dashboard
- `runpod/template.json`, `runpod/sync_template.py` — default RunPod template and API sync
- `.github/workflows/docker.yml` — image build/publish and template update
- `dataset_import.py` — zip analysis and extraction into AI Toolkit dataset folders
- `dataset_export.py` — dataset folders to a flat portable zip
