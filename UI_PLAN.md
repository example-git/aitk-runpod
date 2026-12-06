# AI-Toolkit Workspace — UI & UX Overhaul Plan

Grounded against the live pod (`213.173.105.23:30217`, pod `omow2hn4ackqyp`) and the current codebase (`nginx/dashboard.html`, `nginx/aitk.conf`, `hub.py`, `remotes.py`, `pod.py`, `supervisord.conf`, `start.sh`).

---

## Live-Pod Findings & Runtime Gotchas That Shape the Design

1. **Gotcha #1 — RunPod overwrites `/usr/bin/rclone` at pod boot with an ancient `v1.58.1` (Dec 2022)**:
   - Even when the Docker image installs modern `rclone`, RunPod's container runtime bind-mounts/injects its own `v1.58.1` binary onto `/usr/bin/rclone` when the pod boots. That 2022 binary's shared Google Drive `client_id` immediately hits 403 `RATE_LIMIT_EXCEEDED` 60s lockups and lacks modern Dropbox batch-commit flags.
   - **Fix (startup fetch into `/workspace/.local/bin/rclone` + full-path calls everywhere)**:
     - On container startup (`start.sh`), run a dedicated bootstrap helper (`/opt/hub/ensure_rclone.sh`, invoked from `start.sh` before `supervisord`) that installs/updates the latest upstream `rclone` (`https://downloads.rclone.org/rclone-current-linux-amd64.zip`, falling back to the image-baked `/usr/local/bin/rclone` copy if `downloads.rclone.org` is temporarily unreachable) directly into **`/workspace/.local/bin/rclone`** (`chmod 0755`, atomic `.tmp` rename, skipping re-download if `/workspace/.local/bin/rclone` already matches the latest `version.txt` or was checked recently).
     - Export `AITK_RCLONE_BIN=/workspace/.local/bin/rclone` and prepend `/workspace/.local/bin` to `PATH` in `/etc/rp_environment` (so interactive SSH shells also get the `/workspace` binary instead of `/usr/bin/rclone`; avoid `RCLONE_*` env names that aren't real rclone flags).
     - All Python code (`remotes.rclone_bin()` used by `remotes.py` and `hub.py`) resolves **`/workspace/.local/bin/rclone` by explicit full path** (never bare `"rclone"` and never `/usr/bin/rclone`), completely preventing RunPod's `/usr/bin/rclone` overwrite from ever touching our sync/OAuth/check calls.

2. **Gotcha #2 — AI Toolkit `Settings` table defaults to `/app/ai-toolkit/*` & Cloudflare censors `root@<ip>`**:
   - Even with `/app/ai-toolkit/{output,datasets,models,data,config}` symlinked to `/workspace/ai-toolkit/*`, AI Toolkit's Prisma/SQLite `Settings` table initializes `TRAINING_FOLDER`, `DATASETS_FOLDER`, `MODELS_PATH`, and `DATA_ROOT` to `/app/ai-toolkit/...` unless explicitly seeded in `/workspace/ai-toolkit/aitk_db.db`.
   - Meanwhile, Cloudflare's proxy on `*.proxy.runpod.net` scans HTML responses for `user@host` patterns and rewrites `root@213.173.105.23` into `[email protected]`, breaking copy-pasted SSH and `rsync` commands.
   - **Fix**:
     - `aitk.py` `cmd_link_workspace()` seeds `/workspace/ai-toolkit/{output,datasets,models,data}` into `Settings` whenever unset or still pointing at `/app/ai-toolkit/*` (preserving any custom user paths).
     - `pod.py`, `hub.py`, and the new Pod Info pop-down format SSH and `rsync` commands with `-l root` (`ssh -l root -p <port> <ip>` and `rsync -avP -e 'ssh -l root -p <port>' <ip>:/workspace/...`) plus `<!--email_off-->` wrappers so `@` never appears in command strings.

3. **Gotcha #3 — Dropbox small-file dataset sync crawls at ~170 KiB/s under default rclone settings**:
   - Loose-file datasets have thousands of tiny image + `.txt` caption pairs. With rclone's default `--transfers 4` and unbatched commits, Dropbox serializes per-file namespace lock commits (`~3–4 files/s`, ~170 KiB/s observed on the 1,902-file dataset).
   - **Fix**: `remotes.transfer_flags(remote)` injects backend-aware tuning on every `/workspace/.local/bin/rclone` transfer (`--transfers 64 --checkers 32 --dropbox-batch-mode sync --dropbox-batch-size 64 --dropbox-chunk-size 128M` for Dropbox; `--transfers 8 --checkers 16 --drive-chunk-size 128M --fast-list` for Google Drive; `--transfers 32 --checkers 32 --fast-list` for S3/R2/B2), paired with lightweight `rclone about` reachability checks (`15s` timeout + explicit rate-limit reporting) instead of root `lsf` listings.

4. **Iframe embedding blockers currently on `/hub/*`**:
   - `hub.py` sends `X-Frame-Options: DENY` and `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; form-action 'self'` (no `script-src`, no `connect-src`, no `frame-ancestors 'self'`).
   - AI Toolkit (`/dashboard`, `/datasets/<name>`, `/jobs/new`) sends **no** `X-Frame-Options` or `CSP` and uses `flex h-screen`, so it embeds cleanly in a same-origin iframe at `calc(100vh - 40px)`.
   - Fix: change `/hub/*` headers to `X-Frame-Options: SAMEORIGIN` and `Content-Security-Policy: default-src 'self'; style-src 'unsafe-inline'; script-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'self'; form-action 'self'`, and suppress `/hub/*`'s internal `<header>` whenever loaded inside the shell (`?embed=1` or `window.self !== window.top`) so there is never a double navbar.

5. **`supervisorctl tail` currently fails on the live pod**:
   - Tested `supervisorctl tail -500 hub` and `supervisorctl tail -500 aitk` on the live pod → both returned `ERROR (unknown error reading log)`.
   - Cause: `supervisord.conf` sets `stdout_logfile=/dev/stdout` + `stdout_logfile_maxbytes=0` (`redirect_stderr` / unseekable pipe). `supervisord` cannot seek `/dev/stdout` to answer `supervisorctl tail` RPC calls.
   - Fix: point each program in `supervisord.conf` (`sshd`, `hub`, `nginx`, `aitk-init`, `aitk`) at real rotating log files in `/var/log/supervisor/<program>.log` (`redirect_stderr=true`, `stdout_logfile_maxbytes=10MB`, `stdout_logfile_backups=2`) **and** add a lightweight `tail -qF` forwarder to `/proc/1/fd/1` in `start.sh` so RunPod's outer container log view still gets stdout while `supervisorctl tail <service>` works reliably for the Status terminal box.

6. **Custom default sync directory inside `rclone.conf` works cleanly**:
   - Verified on the live pod with `rclone`: adding `aitk_default_dir = ai-toolkit` inside a remote's `[gdrive]` / `[dropbox]` section in `/workspace/.config/rclone/rclone.conf` produces zero warnings or errors on `rclone listremotes`, `rclone about`, `rclone lsf`, and `rclone copy`/`sync`. No sidecar JSON file needed — the remote's default sync path travels right inside `rclone.conf` on `/workspace`.

7. **AI Toolkit dataset deep-link route**:
   - Verified `/datasets/<datasetName>` (`ui/src/app/datasets/[datasetName]/page.tsx`, e.g. `/datasets/h3_minimax_dataset_regular` returned HTTP 200 on the live pod). Navigating the embedded AI Toolkit iframe to `/datasets/<datasetName>` opens that dataset's image/caption grid directly.

---

## 1. Branding: "AI-Toolkit Workspace"

Rename all user-facing occurrences of `Workspace Hub` / `AI Toolkit pod` across every page and header:
- Shell `<title>`, top bar brand badge, login card header/subtitle, `/hub/*` standalone `<title>` suffix (`· AI-Toolkit Workspace`), and startup log banner (`AI-Toolkit Workspace on ...`).
- Keep internal `/hub/` URL prefix and `hub_session` cookie name unchanged so existing bookmarks/sessions and nginx `auth_request` routing stay simple.

---

## 2. Persistent Slim Top Navigation Bar & Embedded Shell (`/` → `nginx/dashboard.html`)

Replace the static card-grid landing page at `/` with the **AI-Toolkit Workspace** app shell:

- **Layout**:
  - Top bar fixed at **`40px` height** (`#141417`, `1px solid #27272a` bottom border), flexbox 3-zone layout:
    - **Left**: `AI-Toolkit Workspace` compact wordmark + subtle GPU utilization/VRAM pill (`L4 · 1.2/23 GB · 34°C`).
    - **Center**: segmented pill buttons (`AI Toolkit`, `Files`, `Datasets`, `Sync & Status`) centered horizontally with a high-contrast active state (filled accent/surface pill + bottom indicator bar + `aria-current="page"`).
    - **Right**:
      - **Quick Sync** dropdown/trigger (when ≥1 remote is configured) or `+ Remote` button (opens Remotes modal).
      - **Pod Info** pop-down trigger (`omow2hn4ackqyp ▾` with status dot).
      - **Log out** icon/button.
- **Dual-iframe viewport (`height: calc(100vh - 40px)`)**:
  - **Iframe A (`#aitk-frame`, default src `/dashboard`)**: stays **permanently mounted** in the DOM (`display: block` when `AI Toolkit` tab is active, `display: none` when viewing a Hub tab). Switching to `Files`, `Datasets`, or `Sync & Status` and back **never reloads AI Toolkit** or interrupts an in-progress `New Job` form or live loss graph.
  - **Iframe B (`#hub-frame`)**: loads `/hub/browse/`, `/hub/datasets`, or `/hub/sync` (`Sync & Status`) when one of those center tabs is selected. Syncs current sub-route into the parent URL hash (`#/aitk/datasets/my_set`, `#/files/ai-toolkit/output`, `#/datasets`, `#/sync`) so browser refresh keeps your active tab and path.
  - **Cross-frame navigation helper (`window.parent.postMessage`)**:
    - Clicking a dataset link inside `/hub/datasets` or `/hub/jobs/<id>` sends `{ type: "open-aitk", path: "/datasets/<name>" }` to the parent shell, which switches the centered active tab to **AI Toolkit** and navigates `#aitk-frame` to `/datasets/<name>` (falling back to a normal `<a href="/datasets/<name>" target="_top">` if `/hub/*` was opened standalone).

---

## 3. Pod Info Pop-Down (Replaces Dedicated `/hub/pod` Page)

Clicking the **Pod** button on the right side of the top bar opens an anchored popover panel (`z-index` above the iframes, closes on outside click or `Esc`) without leaving the current AI Toolkit or Workspace view:

- **Compact key-value grid**: Pod ID, Datacenter (`EU-RO-1`), Hostname, GPU/CPU count, CUDA / PyTorch (`13.0.3 / 2.13.0+cu130`), Public IP + TCP port mappings, Network Volume status (or warning that `/workspace` is pod-local), and free/total `/workspace` disk bar.
- **One-click copy rows** (using `-l root` syntax, zero `@` symbols):
  - `SSH`: `ssh -l root -p <port> <ip>` + `Copy` button
  - `Pull runs`: `rsync -avP -e 'ssh -l root -p <port>' <ip>:/workspace/ai-toolkit/output/ ./aitk-output/` + `Copy` button
  - `Push dataset`: `rsync -avP -e 'ssh -l root -p <port>' ./my_dataset/ <ip>:/workspace/ai-toolkit/datasets/my_dataset/` + `Copy` button
- **Pod power controls** (inline with confirmation step before firing `POST /hub/pod/restart` or `POST /hub/pod/stop` via `fetch`):
  - `Restart Container` and `Stop Pod` buttons right in the footer of the pop-down.
- Keep `/hub/pod` redirecting to `/#/sync` (or returning JSON via `/hub/api/status`) so nothing 404s.

---

## 4. Centered, Polished Login Page (`/hub/login`)

Redesign `login_page()` in `hub.py` when unauthenticated:
- Full-viewport centered card (`min-height: 100vh; display: grid; place-items: center; background: radial-gradient(...) #0d0d10`), no empty top `<header>` bar.
- Clean `380px` card (`#16161a`, subtle `1px solid #2a2a32` border, rounded `12px`, soft shadow):
  - Title: **AI-Toolkit Workspace**
  - Subtitle: pod ID / GPU badge if present, plus *"Sign in to access AI Toolkit, datasets, files, and cloud sync."*
  - Full-width password input with focus ring, show/hide toggle, and full-width primary **Sign in** button.
  - Inline error banner above the input on 401.

---

## 5. Upload Progress Indicator

Currently `POST /hub/datasets/upload` is a plain HTML `<form enctype="multipart/form-data">` submit, which sits on a blank browser spinner for hundreds of MBs.

- **XHR upload with live progress bar**:
  - Intercept the upload form on `/hub/datasets` (and drag-and-drop onto the upload dropzone) with `XMLHttpRequest` + `xhr.upload.onprogress`.
  - Show a determinate progress bar with:
    - Percentage (`64%`), transferred / total (`158.2 MB / 246.2 MB`), live upload speed (`42.1 MB/s`), and `ETA 2s`.
    - Stage transition once bytes hit 100%: *"Analyzing archive..."* while waiting for the server's `303` redirect to `/hub/datasets/plan?...`, plus a **Cancel** button (`xhr.abort()`).
  - Also report progress into the parent shell (`postMessage`) so if the user switches back to the `AI Toolkit` tab mid-upload, the bottom-right toast shows the active upload progress too.
  - Keep standard form POST fallback if JS is disabled, and make `/hub/datasets/upload` return JSON `{ redirect: "/hub/datasets/plan?..." }` when `Accept: application/json` / `X-Requested-With: XMLHttpRequest` is sent so XHR doesn't double-fetch the plan HTML before navigating.

---

## 6. Compact, Space-Efficient File Browser (`/hub/browse/...`)

Current issues observed on live `/hub/browse/`: full-width sparse table (`width: 100%` with `td.name { width: 100% }` pushing size/date/actions far to the right edge), tall row padding, separate paragraphs for breadcrumbs and toolbar, and no quick jumps to the folders you actually care about.

- **Single compact toolbar row** combining:
  - Breadcrumb path chips (`workspace / ai-toolkit / output / ...`) on the left.
  - Quick-jump pills (`Output`, `Datasets`, `Models`, `Configs`, `Exports`) so you're 1 click from training runs or datasets from anywhere.
  - Right-aligned folder actions: `Quick Sync ▾` (push/pull current folder to default remote dir), `Zip Folder`, and compact disk free readout (`439 GB free`).
- **Dense, bounded table layout**:
  - Constrain max container width (`1280px` centered) or crisp dense grid with tight row height (`28–32px`, `padding: 4px 10px`, subtle hover highlight, monospace size/timestamp columns right-next to filenames instead of stranded 1500px away).
  - Clear file/folder type icons (folder, image, video, `.safetensors` checkpoint, `.yaml`/`.txt`, `.zip`), inline image thumbnail preview on hover/click modal for sample inspection, and compact action pills (`dl`, `zip`, `sync`, `import` for `.zip`).

---

## 7. Remotes Collapsed into a Modal + Default Sync Directory per Remote

Instead of a separate top-level `/hub/remotes` nav destination with 6 stacked `<fieldset>` forms:

- **Where it lives**:
  - Accessible via a **Manage Remotes** button on the **Sync & Status** page (and from the top-bar Quick Sync menu when configuring remotes), opening a clean **tabbed modal dialog** (`<dialog>` / overlay modal):
    - **Configured Remotes list** at the top of the modal showing `Name`, `Type`, **`Default Sync Dir`** (editable inline!), `Test`, and `Delete`.
    - **Add / Edit Remote** provider tabs (only one form visible at a time instead of a 9 KB wall of 6 forms): `OAuth (Drive / Dropbox / Box)` | `S3 / R2` | `B2` | `SFTP` | `Token` | `Raw rclone.conf`.
  - All remote actions (`test`, `delete`, `oauth-start`, `oauth-finish`, `s3`, `b2`, `sftp`, `token`, `raw`, `set-default-dir`) get JSON responses when called via `fetch(..., { headers: { Accept: "application/json" } })` so the modal updates in place (including the 2-step OAuth sign-in URL → paste `127.0.0.1:53682` callback flow) without full-page reloads.
- **Default Sync Directory saved with each remote (`aitk_default_dir` in `rclone.conf`)**:
  - Every remote creation form includes a **Default remote directory** field, prefilled with **`ai-toolkit`** (e.g. `gdrive:ai-toolkit` or `dropbox:ai-toolkit`).
  - Stored directly in that remote's section in `/workspace/.config/rclone/rclone.conf` as `aitk_default_dir = <path>` (`remotes.py` reads/writes it alongside `remotes()` -> `[{"name": "gdrive", "type": "drive", "default_dir": "ai-toolkit"}, ...]`).

---

## 8. Quick Sync Buttons & Sensible Form Prefills Everywhere

### A. Quick Sync Buttons (Accounting for Configured Remotes & `default_dir`)
- **Top Bar Quick Sync menu** + **Sync & Status page header** + **File Browser / Datasets rows**:
  - Pick active remote (auto-selects your primary/first remote, or remembers last-used remote; if multiple remotes exist, a compact selector switches target remote).
  - One-click preset actions using `<remote>:<default_dir>/<subpath>`:
    1. **Push Output Runs** → `copy` `/workspace/ai-toolkit/output` → `<remote>:<default_dir>/output`
    2. **Push Datasets** → `copy` `/workspace/ai-toolkit/datasets` → `<remote>:<default_dir>/datasets`
    3. **Pull Datasets** → `copy` `<remote>:<default_dir>/datasets` → `/workspace/ai-toolkit/datasets`
    4. **Push Configs & DB** → `copy` `/workspace/ai-toolkit/config` → `<remote>:<default_dir>/config`
  - **Per-folder Quick Sync** in `/hub/browse/<rel>` and per-dataset row in `/hub/datasets`:
    - Clicking `Push to <remote>` on `ai-toolkit/output/my_lora` immediately starts a background copy job to `<remote>:<default_dir>/output/my_lora` (stripping any redundant `ai-toolkit/` prefix when `default_dir` already ends in `ai-toolkit`, so you don't get `ai-toolkit/ai-toolkit/output/...`) and pops up the live progress toast.

### B. Aggressive Default Prefills Across Every Hub Input Form
Audited every `<input>` and `<select>` on the live pod — here is what was blank and what will now prefill automatically:

| Surface / Form | Current Live Value | New Prefilled Default |
| --- | --- | --- |
| **Datasets → Upload zip**: `name` | empty | Auto-fills via JS as soon as a file is chosen (sanitized zip filename stem, editable before upload) |
| **Datasets → Export**: destination, `remote`, `remote_path` | `workspace` radio; hardcoded `ai-toolkit/datasets` | Selects `remote` radio by default when a remote exists, preselects primary remote, prefills `<default_dir>/datasets` |
| **Sync → Custom Transfer**: `local` | empty `""` (unless `?path=` passed) | Prefills `ai-toolkit/output` (plus 1-click preset chips for `ai-toolkit/output`, `ai-toolkit/datasets`, `ai-toolkit/models`, `ai-toolkit/config`) |
| **Sync → Custom Transfer**: `remote` | `<input list="remotes">` empty text box! | `<select>` pre-selecting the first/default remote automatically |
| **Sync → Custom Transfer**: `remote_path` | empty `""` | Auto-derived & live-synced from `remote`'s `default_dir` + `local` subpath (e.g. `ai-toolkit/output`, updates dynamically as you change `local` or `remote` unless manually edited) |
| **Remotes Modal → OAuth**: `name` & `default_dir` | empty `""` | Auto-prefills `gdrive` / `dropbox` / `box` when switching the Service dropdown (unless user typed a custom name), and `default_dir` = `ai-toolkit` |
| **Remotes Modal → S3/R2**: `name`, `region`, `endpoint`, `default_dir` | empty `""` | Switching Provider prefills `name` (`r2` / `s3` / `wasabi`), `region` (`auto` for Cloudflare R2, `us-east-1` for AWS), endpoint template hint, `default_dir` = `ai-toolkit` |
| **Remotes Modal → B2**: `name`, `default_dir` | empty `""` | `name` = `b2`, `default_dir` = `ai-toolkit` |
| **Remotes Modal → SFTP**: `name`, `port`, `user`, `default_dir` | only `port=22` | `name` = `nas`, `port` = `22`, `user` = `root`, `default_dir` = `ai-toolkit` |
| **Remotes Modal → Token**: `type`, `name`, `default_dir` | empty `""` | `<select>`/`datalist` defaulting to `drive`, `name` = `gdrive`, `default_dir` = `ai-toolkit` |

---

## 9. Dataset Links Straight into Embedded AI Toolkit (`/datasets/<DATASETNAME>`)

- **On `/hub/datasets` (Datasets table)**:
  - Each dataset row gets an **`Open in AI Toolkit ↗`** action alongside `browse`, `quick sync`, and `export`.
  - Clicking it tells the parent shell to activate the **AI Toolkit** tab and navigate `#aitk-frame` directly to **`/datasets/<datasetName>`** (for control companion folders like `foo_control`, still links `/datasets/foo_control` since AI Toolkit lists all top-level folders in `DATASETS_FOLDER`).
- **After Dataset Import finishes** (both in the import job view/status card and in the completion toast):
  - Renders a prominent clickable button: **`Open <datasetName> in AI Toolkit`** → switches straight to `/datasets/<datasetName>` in the embedded AI Toolkit view (plus a secondary link to `New Training Job` `/jobs/new`).

---

## 10. Dismissible Sync/Job Progress Toast + Dedicated Sync & Status Page with Realtime Container Logs

### A. Dismissible Live Progress Toast (Global in the Parent Shell)
- Rendered in the bottom-right corner of the parent shell (`/`) so it stays visible whether you're inside **AI Toolkit**, **Files**, or **Datasets**:
  - Polls `GET /hub/api/status` every **2.5s** while any job (`sync`, `dataset` import/export) is `running` (and every 8s when idle).
  - Parses rclone's latest one-line stats output (`25.5 MiB / 246.2 MiB, 10%, 18.4 MiB/s, ETA 12s (xfr#183/1902)`) or dataset extraction progress (`extracted 1500/2835`) on the backend and includes structured `{ id, kind, summary, status, percent, progress_text, result_dataset }` in `/hub/api/status`.
  - Shows job title, mini progress bar, transfer speed/ETA, a **`Details`** link (switches to the **Sync & Status** tab focused on that job), **`Open in AI Toolkit`** button when a dataset import finishes, and an **`×` Dismiss** button (remembers dismissed `job_id` in `sessionStorage` so a dismissed job doesn't pop back up on the next poll unless a new job starts).

### B. Unified "Sync & Status" Page (`/hub/sync`) + Realtime `supervisorctl` Terminal Box
Combining Cloud Sync, active/recent job logs, and the realtime container log terminal onto the **Sync & Status** page avoids adding extra top-bar clutter while giving one operational control room:

1. **Top Row**:
   - **Quick Sync bar** (1-click Push Output, Push Datasets, Pull Datasets + **Manage Remotes** modal button).
   - **Custom Transfer card** (with all fields prefilled as in §8B).
2. **Middle Row — Active & Recent Jobs**:
   - Live-refreshing table/accordion of sync, import, and export jobs with inline progress bar, `Stop` button for running jobs, expandable job log `<pre>`, and `Open <name> in AI Toolkit` link for completed dataset imports.
3. **Bottom Row — Realtime Container Logs Terminal (`supervisorctl`)**:
   - Dark terminal-themed pane (`#09090b` background, monospace font, ANSI color stripping/basic highlighting, sticky-bottom auto-scroll that pauses when you scroll up, `Pause`, `Clear view`, and line-count selector).
   - **Service filter tabs** right in the terminal header: `All (combined)` | `aitk` | `hub` | `nginx` | `sshd` | `aitk-init` (plus live `RUNNING` / `EXITED` badge from `supervisorctl status` and a `Restart service` button for `aitk` / `hub`).
   - **Backend endpoint**:
     - Fix `supervisord.conf` so each program logs to `/var/log/supervisor/<name>.log` (while `start.sh` tails them to container stdout `/proc/1/fd/1` so RunPod's web console logs still work).
     - Add `GET /hub/api/logs?service=aitk&offset=<byte_offset>&bytes=32768` (or SSE `/hub/api/logs/stream?service=aitk`) backed by `supervisorctl tail <service> <bytes>` (and byte-offset incremental reads for smooth 1.5s/SSE streaming with zero flicker).

---

## Implementation Touchpoints (When Approved)

| File | Planned Changes |
| --- | --- |
| `ensure_rclone.sh` & `start.sh` | Container startup script that fetches/updates the latest upstream `rclone` into `/workspace/.local/bin/rclone` (with image-baked `/usr/local/bin/rclone` fallback), exports `AITK_RCLONE_BIN=/workspace/.local/bin/rclone`, prepends `/workspace/.local/bin` to SSH `PATH`, and sets up per-service rotating log files under `/var/log/supervisor/` + `tail -qF` tee to container stdout. |
| `supervisord.conf` | Point `sshd`, `hub`, `nginx`, `aitk-init`, and `aitk` at `/var/log/supervisor/<program>.log` so `supervisorctl tail <program>` works reliably. |
| `remotes.py` | Resolve `rclone_bin()` strictly to `/workspace/.local/bin/rclone` (via `AITK_RCLONE_BIN` / explicit full path, never `/usr/bin/rclone`); read/write `aitk_default_dir` inside `rclone.conf` sections; return structured remote dicts `{name, type, default_dir}`; keep per-backend fast transfer flags (`--transfers 64 --dropbox-batch-mode sync` etc.). |
| `pod.py` | `-l root` SSH/rsync commands without `@` + disk/GPU summary helpers for the pop-down. |
| `hub.py` | Rebrand to **AI-Toolkit Workspace**; invoke rclone strictly via `remotes.rclone_bin()` (`/workspace/.local/bin/rclone`); `X-Frame-Options: SAMEORIGIN` + embed mode (`?embed=1` hides internal `<header>`); redesigned centered `/hub/login`; XHR upload endpoint support; compact `/hub/browse/` UI; Remotes modal + JSON endpoints; Quick Sync endpoints + prefilled forms; structured job progress parser in `/hub/api/status`; `GET /hub/api/logs` (`supervisorctl status` + `supervisorctl tail`); dataset completion links to `/datasets/<name>`. |
| `nginx/dashboard.html` | Replace static landing page with the slim `40px` centered-nav shell, persistent `#aitk-frame` + `#hub-frame` switcher, Pod Info pop-down, Quick Sync menu, and dismissible live sync/upload/import toast. |
| `nginx/aitk.conf` | Ensure SSE/log endpoints and large XHR uploads stream cleanly without proxy buffering. |
| `aitk.py` & `Dockerfile` | Seed `/workspace/ai-toolkit/*` folder paths into `aitk_db.db`, bake `/usr/local/bin/rclone` fallback, and copy `ensure_rclone.sh` into `/opt/hub/ensure_rclone.sh`. |
