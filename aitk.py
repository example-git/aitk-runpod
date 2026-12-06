#!/usr/bin/env python3
"""Fetch, install, update and launch an AI Toolkit checkout inside the container.

Commands:
  fetch            clone AITK_REPO at AITK_REF into AITK_DIR (image build)
  install          sync python/node deps via the checkout's own manager, build the UI
  update           on start: re-fetch (env override or baked source) and install if the commit changed
  link-workspace   move persistent toolkit dirs + database onto the workspace volume
  launch           exec the UI (worker + web) with the manager's runtime environment

Environment:
  AITK_REPO        git URL (https). Build default: upstream. Runtime default: the baked source
  AITK_REF         branch, tag or commit. Build default: main. Runtime default: the baked ref
  AITK_GIT_TOKEN   token/password for private repos (or the build secret aitk_git_token)
  AITK_GIT_USER    username for the token (default x-access-token, works for GitHub)
  AITK_UPDATE      1 (default) re-fetch the ref on start, 0 keep the baked commit
                   unless AITK_REPO/AITK_REF override it
  AITK_DIR         checkout location (default /app/ai-toolkit)
  WORKSPACE        persistent volume (default /workspace)
"""

import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

DEFAULT_REPO = "https://github.com/ostris/ai-toolkit.git"
DEFAULT_REF = "main"
AITK_DIR = Path(os.environ.get("AITK_DIR", "/app/ai-toolkit"))
WORKSPACE = Path(os.environ.get("WORKSPACE", "/workspace"))
ENV_JSON_FILE = WORKSPACE / ".config" / "aitk-workspace" / "env.json"
SOURCE_FILE = Path("/opt/aitk/source.json")
TOKEN_SECRET = Path("/run/secrets/aitk_git_token")
PERSISTED_DIRS = ["output", "datasets", "data", "models", "config"]
PERSISTED_DB = "aitk_db.db"

# The manager detects CUDA through nvidia-smi, which does not exist during
# `docker build`. The image targets CUDA 13 hosts, so hand it that directly.
CUDA_VERSION = "13.0"


def log(msg: str):
    print(f"[aitk] {msg}", flush=True)


def die(msg: str):
    print(f"[aitk] error: {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


def run(cmd: list[str], cwd: Path | None = None, env: dict | None = None, capture: bool = False) -> str:
    result = subprocess.run(cmd, cwd=cwd, env=env, check=False, text=True, stdout=subprocess.PIPE if capture else None)
    if result.returncode != 0:
        die(f"command failed ({result.returncode}): {' '.join(cmd)}")
    return result.stdout.strip() if capture else ""


# ------------------------------------------------------------------ git


BLANK_PRESETS = {"", "none", "null", "unset", "<unset>", "<optional>", "<none>"}
UNRESOLVED_SECRET_RE = re.compile(r"^\$?\{\{\s*(?:RUNPOD_SECRET_)?[A-Za-z0-9_.\-]+\s*\}\}$")


def clean_env_val(name: str, extra_blanks: tuple[str, ...] = ()) -> str:
    val = os.environ.get(name, "").strip()
    low = val.lower()
    if low in BLANK_PRESETS or low in extra_blanks or UNRESOLVED_SECRET_RE.match(val):
        return ""
    return val


def git_token() -> str:
    token = clean_env_val("AITK_GIT_TOKEN")
    if not token and TOKEN_SECRET.is_file():
        raw = TOKEN_SECRET.read_text().strip()
        if raw.lower() not in BLANK_PRESETS:
            token = raw
    return token


def git_user() -> str:
    return clean_env_val("AITK_GIT_USER", ("default",)) or "x-access-token"


def git(args: list[str], capture: bool = False) -> str:
    """git with credentials supplied from the environment, never stored in the repo config or URL."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_LFS_SKIP_SMUDGE"] = "1"
    cmd = ["git", "-C", str(AITK_DIR), "-c", "credential.helper="]
    token = git_token()
    if token:
        env["AITK_GIT_TOKEN"] = token
        env["AITK_GIT_USER"] = git_user()
        helper = '!f() { test "$1" = get || exit 0; echo "username=$AITK_GIT_USER"; echo "password=$AITK_GIT_TOKEN"; }; f'
        cmd += ["-c", f"credential.helper={helper}"]
    return run(cmd + args, env=env, capture=capture)


def normalize_repo(repo: str) -> str:
    return repo.strip().rstrip("/").removesuffix(".git")


def remote_head(repo: str, ref: str) -> str | None:
    """Resolve the remote commit SHA for ref via ls-remote without downloading objects."""
    AITK_DIR.mkdir(parents=True, exist_ok=True)
    if not (AITK_DIR / ".git").is_dir():
        git(["init", "-q"])
        git(["remote", "add", "origin", repo])
    else:
        git(["remote", "set-url", "origin", repo])
    if len(ref) == 40 and all(c in "0123456789abcdefABCDEF" for c in ref):
        return ref.lower()
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    cmd = ["git", "-C", str(AITK_DIR), "-c", "credential.helper="]
    token = git_token()
    if token:
        env["AITK_GIT_TOKEN"] = token
        env["AITK_GIT_USER"] = git_user()
        helper = '!f() { test "$1" = get || exit 0; echo "username=$AITK_GIT_USER"; echo "password=$AITK_GIT_TOKEN"; }; f'
        cmd += ["-c", f"credential.helper={helper}"]
    res = subprocess.run(
        cmd + ["ls-remote", repo, ref, f"refs/heads/{ref}", f"refs/tags/{ref}", f"refs/tags/{ref}^{{}}"],
        env=env,
        check=False,
        text=True,
        stdout=subprocess.PIPE,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return None
    sha = None
    for line in res.stdout.strip().splitlines():
        parts = line.split()
        if len(parts) >= 2:
            sha = parts[0]
            if parts[1].endswith("^{}") or parts[1] == f"refs/heads/{ref}":
                return sha
    return sha


def checkout(repo: str, ref: str) -> str:
    AITK_DIR.mkdir(parents=True, exist_ok=True)
    if not (AITK_DIR / ".git").is_dir():
        git(["init", "-q"])
        git(["remote", "add", "origin", repo])
    else:
        git(["remote", "set-url", "origin", repo])
    log(f"fetching {repo} @ {ref}")
    git(["fetch", "--depth", "1", "--no-tags", "origin", ref])
    git(["checkout", "-q", "--force", "--detach", "FETCH_HEAD"])
    git(["clean", "-fdq", "-e", ".venv", "-e", "venv", "-e", ".uv", "-e", ".ffmpeg", "-e", ".node", "-e", "ui/node_modules"])
    commit = git(["rev-parse", "HEAD"], capture=True)
    log(f"checked out {commit}")
    return commit


def read_source() -> dict:
    if SOURCE_FILE.is_file():
        return json.loads(SOURCE_FILE.read_text())
    return {}


def write_source(repo: str, ref: str, commit: str):
    SOURCE_FILE.parent.mkdir(parents=True, exist_ok=True)
    SOURCE_FILE.write_text(json.dumps({"repo": repo, "ref": ref, "commit": commit}, indent=2) + "\n")


# ------------------------------------------------------------------ manager


def manager_python(code: str):
    """Run a snippet against the checkout's own manager package (stdlib-only, system python)."""
    run([sys.executable, "-c", f"import sys; sys.path.insert(0, {str(AITK_DIR)!r})\n{code}"], cwd=AITK_DIR)


def manager_env() -> dict:
    """The manager's launch environment: venv, local ffmpeg/node on PATH and LD_LIBRARY_PATH."""
    out = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import sys, json; sys.path.insert(0, {str(AITK_DIR)!r})\n"
            "from manager import launch\nprint(json.dumps(launch.build_env()))",
        ],
        cwd=AITK_DIR,
        check=False,
        text=True,
        stdout=subprocess.PIPE,
    )
    if out.returncode != 0:
        die("could not build the manager launch environment")
    return json.loads(out.stdout)


def detection_literal() -> str:
    arch = platform.machine().lower()
    arch = {"amd64": "x86_64", "arm64": "aarch64"}.get(arch, arch)
    detection = {
        "os": "linux",
        "arch": arch,
        "python": platform.python_version(),
        "nvidia": {"gpus": [], "driver": None, "cuda_version": CUDA_VERSION},
        "rocm": None,
        "backend": "cuda",
    }
    return json.dumps(detection)


def install():
    if not (AITK_DIR / "manager").is_dir():
        die(f"{AITK_DIR} has no manager/ package; this ref predates the AI Toolkit manager")
    log("syncing environment with the checkout's manager")
    manager_python(
        "import json\n"
        "from manager import env, spec\n"
        f"detection = json.loads({detection_literal()!r})\n"
        "env.sync(spec.build_spec(detection), detection)"
    )
    env = manager_env()
    ui = AITK_DIR / "ui"
    log("building UI")
    run(["npx", "prisma", "generate"], cwd=ui, env=env)
    run(["npm", "run", "build"], cwd=ui, env=env)


def clean_build_caches():
    """Remove non-mounted download/build caches so they are not baked into Docker layers."""
    for d in [
        AITK_DIR / ".uv" / "cache",
        AITK_DIR / "ui" / ".next" / "cache",
    ]:
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)
    for tmp in Path("/tmp").glob("aitk_*"):
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ commands


def cmd_fetch():
    repo = clean_env_val("AITK_REPO", ("default",)) or DEFAULT_REPO
    ref = clean_env_val("AITK_REF", ("default",)) or DEFAULT_REF
    commit = checkout(repo, ref)
    write_source(repo, ref, commit)


def unlink_workspace_links():
    for name in PERSISTED_DIRS + [PERSISTED_DB]:
        path = AITK_DIR / name
        if path.is_symlink():
            path.unlink()


def cmd_update():
    mode = clean_env_val("AITK_UPDATE") or "1"
    if mode not in ("0", "1"):
        die(f"AITK_UPDATE must be 0 or 1, got {mode!r}")
    baked = read_source()
    baked_repo = baked.get("repo") or DEFAULT_REPO
    baked_ref = baked.get("ref") or DEFAULT_REF
    baked_commit = baked.get("commit")
    raw_repo = clean_env_val("AITK_REPO", ("default",))
    if raw_repo and normalize_repo(raw_repo) == normalize_repo(DEFAULT_REPO) and normalize_repo(baked_repo) != normalize_repo(DEFAULT_REPO):
        # if image was built from a custom repo and template left default upstream preset, treat as blank unless explicitly intended
        raw_repo = ""
    raw_ref = clean_env_val("AITK_REF", ("default",))
    if raw_ref == DEFAULT_REF and baked_ref != DEFAULT_REF:
        raw_ref = ""
    repo = raw_repo or baked_repo
    ref = raw_ref or baked_ref
    repo_changed = normalize_repo(repo) != normalize_repo(baked_repo)
    ref_changed = ref != baked_ref
    overridden = repo_changed or ref_changed
    if mode == "0" and not overridden:
        log(f"AITK_UPDATE=0, keeping {baked_repo} @ {baked_commit}")
        return
    remote_sha = remote_head(repo, ref)
    if not repo_changed and baked_commit and remote_sha == baked_commit:
        log(f"already at {repo} @ {ref} ({baked_commit[:7]}), skipping pull")
        if ref_changed:
            write_source(repo, ref, baked_commit)
        return
    log(
        f"pulling {repo} @ {ref} (differs from preloaded {baked_repo} @ {baked_ref} {(baked_commit or '')[:7]})"
    )
    unlink_workspace_links()
    commit = checkout(repo, ref)
    if not repo_changed and commit == baked_commit:
        log("commit matches preloaded build")
        write_source(repo, ref, commit)
        return
    install()
    clean_build_caches()
    write_source(repo, ref, commit)


def cmd_link_workspace():
    base = WORKSPACE / "ai-toolkit"
    base.mkdir(parents=True, exist_ok=True)
    for name in PERSISTED_DIRS:
        src, dst = AITK_DIR / name, base / name
        dst.mkdir(parents=True, exist_ok=True)
        if src.is_dir() and not src.is_symlink():
            for item in src.iterdir():
                target = dst / item.name
                if target.exists() or target.is_symlink():
                    continue
                if item.is_dir() and not item.is_symlink():
                    shutil.copytree(item, target, symlinks=True)
                else:
                    shutil.copy2(item, target, follow_symlinks=False)
            shutil.rmtree(src)
        elif src.is_symlink() or src.exists():
            src.unlink()
        src.symlink_to(dst)

    db_src, db_dst = AITK_DIR / PERSISTED_DB, base / PERSISTED_DB
    if db_src.is_file() and not db_src.is_symlink():
        if not db_dst.exists():
            shutil.copy2(db_src, db_dst)
        db_src.unlink()
    elif db_src.is_symlink():
        db_src.unlink()
    db_src.symlink_to(db_dst)

    run(["npx", "prisma", "db", "push", "--skip-generate"], cwd=AITK_DIR / "ui", env=manager_env())
    if db_dst.is_file():
        try:
            conn = sqlite3.connect(str(db_dst), timeout=5)
            try:
                folder_defaults = {
                    "TRAINING_FOLDER": (str(base / "output"), str(AITK_DIR / "output")),
                    "DATASETS_FOLDER": (str(base / "datasets"), str(AITK_DIR / "datasets")),
                    "MODELS_PATH": (str(base / "models"), str(AITK_DIR / "models")),
                    "DATA_ROOT": (str(base / "data"), str(AITK_DIR / "data")),
                }
                for key, (ws_path, legacy_path) in folder_defaults.items():
                    row = conn.execute("SELECT value FROM Settings WHERE key = ?", (key,)).fetchone()
                    cur_val = (row[0] or "").strip() if row else ""
                    if not cur_val or cur_val == legacy_path:
                        conn.execute(
                            "INSERT INTO Settings (key, value) VALUES (?, ?) "
                            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                            (key, ws_path),
                        )
                hf_token = clean_env_val("HF_TOKEN")
                if hf_token:
                    cur = conn.execute("SELECT value FROM Settings WHERE key = 'HF_TOKEN'").fetchone()
                    if not cur or not (cur[0] or "").strip():
                        conn.execute(
                            "INSERT INTO Settings (key, value) VALUES ('HF_TOKEN', ?) "
                            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                            (hf_token,),
                        )
                        log("seeded HF_TOKEN into AI Toolkit settings")
                conn.commit()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            log(f"note: could not seed settings into db: {exc}")
    log(f"persistent data at {base}")


def load_persisted_env_overrides():
    if not ENV_JSON_FILE.is_file():
        return
    try:
        data = json.loads(ENV_JSON_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    for k, v in data.items():
        if isinstance(k, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k) and isinstance(v, str):
            os.environ[k] = v
    if os.environ.get("HF_TOKEN") and not os.environ.get("HUGGING_FACE_HUB_TOKEN"):
        os.environ["HUGGING_FACE_HUB_TOKEN"] = os.environ["HF_TOKEN"]


def cmd_launch():
    load_persisted_env_overrides()
    env = manager_env()
    for secret_var in ("AITK_GIT_TOKEN", "AITK_GIT_USER", "RUNPOD_API_KEY", "ACCESS_PASSWORD", "ACCESS_PASSWORD_GENERATED"):
        env.pop(secret_var, None)
    os.chdir(AITK_DIR / "ui")
    npm = shutil.which("npm", path=env.get("PATH"))
    if not npm:
        die("npm not found")
    os.execve(npm, [npm, "run", "start"], env)


BOOT_MARKER = Path("/run/aitk-booted")


def cmd_boot_init():
    """One-shot first-start git diff/pull + workspace relink, then trigger aitk via supervisorctl."""
    load_persisted_env_overrides()
    if not BOOT_MARKER.exists():
        try:
            cmd_update()
        finally:
            cmd_link_workspace()
        BOOT_MARKER.write_text("1\n")
    else:
        cmd_link_workspace()
    subprocess.run(["supervisorctl", "-c", "/etc/supervisor/supervisord.conf", "start", "aitk"], check=False)


def cmd_wait_and_launch():
    import time

    while not BOOT_MARKER.exists():
        time.sleep(1)
    cmd_link_workspace()
    cmd_launch()


COMMANDS = {
    "fetch": cmd_fetch,
    "install": lambda: (install(), clean_build_caches()),
    "update": cmd_update,
    "link-workspace": cmd_link_workspace,
    "launch": cmd_launch,
    "boot-init": cmd_boot_init,
    "wait-and-launch": cmd_wait_and_launch,
}


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        die(f"usage: aitk.py {{{'|'.join(COMMANDS)}}}")
    COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    main()
