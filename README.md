# aitk-runpod

RunPod-style container for [AI Toolkit](https://github.com/ostris/ai-toolkit) that fetches the toolkit from git instead of living inside a fork. No models are baked in.

## Build

Run on a linux host with Docker BuildKit:

```
IMAGE=you/aitoolkit-runpod:latest PUSH=1 ./build.sh
AITK_REPO=https://github.com/you/ai-toolkit.git AITK_REF=my-branch AITK_GIT_TOKEN=ghp_xxx ./build.sh
```

Build variables: `IMAGE`, `PUSH`, `PLATFORM` (default `linux/amd64`), `AITK_REPO`, `AITK_REF`, `AITK_GIT_USER`, `AITK_GIT_TOKEN` (passed as a build secret, not stored in the image).

The toolkit's own `manager/` installs the venv, torch, requirements, accelerators, ffmpeg and UI deps, so dependency pins follow the fetched commit.

## Ports

| port | service |
|------|---------|
| 8675 | AI Toolkit UI |
| 8686 | workspace file server |
| 22   | SSH (when `PUBLIC_KEY` is set) |

Host requirement: NVIDIA driver >= 580 (CUDA 13).

## Runtime environment

| variable | effect |
|----------|--------|
| `AITK_REPO` / `AITK_REF` | switch the toolkit source on start (default: what the image was built with) |
| `AITK_UPDATE` | `1` (default) re-fetch the ref on start; `0` keep the baked commit unless `AITK_REPO`/`AITK_REF` override it |
| `AITK_GIT_TOKEN` / `AITK_GIT_USER` | https credentials for private repos; user defaults to `x-access-token` (GitHub), use `oauth2` for GitLab. Unset after the update step |
| `FILES_PASSWORD` | file server password; when unset a random one is generated and printed in the container log |
| `FILES_ROOT` / `FILES_PORT` | file server root (default `/workspace`) and port (default `8686`) |
| `DATASETS_ROOT` | dataset import destination (default: the toolkit's `DATASETS_FOLDER` setting, else `<toolkit>/datasets`) |
| `RCLONE_CONF_B64` | base64 `rclone.conf` written at start |
| `PUBLIC_KEY` | enables SSH |
| `AI_TOOLKIT_AUTH` | AI Toolkit UI auth token (toolkit's own setting) |

## Persistence

On start the toolkit's `output`, `datasets`, `data`, `models`, `config` and `aitk_db.db` are moved to `/workspace/ai-toolkit/` and symlinked back. Hugging Face downloads go to `/workspace/.cache/huggingface`.

## File server

Password login (session cookie held in memory, gone with the container), directory browsing, ranged downloads, streamed zip of any folder, and rclone copy/sync to Google Drive, Dropbox, etc. Add a remote by running `rclone authorize "drive"` (or `"dropbox"`) on a machine with a browser and pasting the token, or by pasting a full `rclone.conf`. RunPod pods have no FUSE, so use copy/sync there; `rclone mount` works on hosts that pass `--device /dev/fuse --cap-add SYS_ADMIN`.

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

Control and mask folders default to the `<name>_control*` and `<name>_mask` siblings and can be changed. Destinations: browser download (streamed), `/workspace/exports/`, or an rclone remote (Google Drive, Dropbox, ...). The remote is checked with a listing first, the zip is staged in `/workspace/.exports/` and removed after upload. Remotes can be tested from **Cloud sync**.

## Files

- `Dockerfile` — image; build context is this folder
- `build.sh` — build/push wrapper
- `aitk.py` — fetch / install / update / link-workspace / launch for the toolkit checkout
- `start.sh` — container entrypoint
- `fileserver.py` — workspace file server (stdlib only)
- `dataset_import.py` — zip analysis and extraction into AI Toolkit dataset folders
- `dataset_export.py` — dataset folders to a flat portable zip
