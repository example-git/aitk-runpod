"""rclone remote management for AI-Toolkit Workspace: config file edits, default sync dirs, and in-browser OAuth.

OAuth without a local rclone: `rclone authorize <type> --auth-no-open-browser` runs inside the pod
and listens on 127.0.0.1:53682. Its /auth?state=... URL redirects to the provider's sign-in page,
which the hub hands to the user. The provider then redirects the user's browser to
http://127.0.0.1:53682/?state=...&code=..., which fails to load on the user's machine; the user
pastes that address back and the hub replays it against the pod's own listener, completing the flow.
"""

import configparser
import http.client
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


DEFAULT_SYNC_DIR = "ai-toolkit"
DEFAULT_DIR_KEY = "aitk_default_dir"

# Ephemeral / regenerable AI Toolkit cache & thumbnail folders/files inside datasets & runs
DEFAULT_EXCLUDE_PATTERNS = (
    ".thumbs/**",
    "**/.thumbs/**",
    ".tmp/**",
    "**/.tmp/**",
    "_latent_cache/**",
    "**/_latent_cache/**",
    "_t_e_cache/**",
    "**/_t_e_cache/**",
    "_text_embedding_cache/**",
    "**/_text_embedding_cache/**",
    "_clip_vision_cache/**",
    "**/_clip_vision_cache/**",
    "_controls/**",
    "**/_controls/**",
    "__pycache__/**",
    "**/__pycache__/**",
    ".aitk_size.*",
    "**/.aitk_size.*",
    ".DS_Store",
    "**/.DS_Store",
    "*.db-wal",
    "**/*.db-wal",
    "*.db-shm",
    "**/*.db-shm",
    "*.db-journal",
    "**/*.db-journal",
    "pid.txt",
    "**/pid.txt",
)

# Transient multi-hundred-MB training optimizer resume state inside output/<run>/
# (Checkpoints, samples/, config.yaml, .job_config.json, notes.md, and logs are always kept)
RUN_BLOAT_EXCLUDE_PATTERNS = (
    "optimizer.pt",
    "**/optimizer.pt",
    "optimizer_*.pt",
    "**/optimizer_*.pt",
)


def rclone_bin() -> str:
    """Return the full path to the /workspace rclone binary so RunPod's /usr/bin/rclone overwrite cannot shadow it."""
    env_bin = os.environ.get("AITK_RCLONE_BIN", "").strip()
    workspace_bin = str(Path(os.environ.get("WORKSPACE", "/workspace")) / ".local" / "bin" / "rclone")
    for candidate in (env_bin, workspace_bin, "/workspace/.local/bin/rclone", "/usr/local/bin/rclone", "/opt/rclone/rclone"):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return os.path.abspath(candidate)
    return workspace_bin


OAUTH_HOST = "127.0.0.1"
OAUTH_PORT = 53682
OAUTH_TIMEOUT = 15 * 60
NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]*$")
LOCAL_AUTH_RE = re.compile(r"http://127\.0\.0\.1:53682/auth\?state=[^\s\"']+")
PASTE_START = "Paste the following into your remote machine --->"
PASTE_END = "<---End paste"

OAUTH_PROVIDERS = {
    "drive": {"label": "Google Drive", "default_name": "gdrive", "extra": {"scope": "drive"}},
    "dropbox": {"label": "Dropbox", "default_name": "dropbox", "extra": {}},
    "box": {"label": "Box", "default_name": "box", "extra": {}},
}
S3_PROVIDERS = {
    "Cloudflare": {"label": "Cloudflare R2", "default_name": "r2", "region": "auto", "endpoint_hint": "https://<account>.r2.cloudflarestorage.com"},
    "AWS": {"label": "Amazon S3", "default_name": "s3", "region": "us-east-1", "endpoint_hint": ""},
    "Wasabi": {"label": "Wasabi", "default_name": "wasabi", "region": "us-east-1", "endpoint_hint": "https://s3.wasabisys.com"},
    "Other": {"label": "Other S3-compatible", "default_name": "s3", "region": "auto", "endpoint_hint": "https://s3.example.com"},
}


def clean_sync_dir(value: str | None) -> str:
    if value is None:
        return DEFAULT_SYNC_DIR
    cleaned = value.strip().replace("\\", "/").strip("/")
    return cleaned


def config_path() -> Path:
    raw = os.environ.get("RCLONE_CONFIG", "").strip()
    if raw and raw.lower() not in {"none", "null", "unset", "default", "<unset>", "<optional>", "<none>"}:
        return Path(raw)
    return Path.home() / ".config/rclone/rclone.conf"


def _load() -> configparser.ConfigParser:
    config = configparser.ConfigParser(interpolation=None)
    config.optionxform = str
    path = config_path()
    if path.exists():
        config.read(path)
    return config


def _save(config: configparser.ConfigParser):
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w") as handle:
        config.write(handle)
    tmp.chmod(0o600)
    tmp.replace(path)


def remotes() -> list[tuple[str, str]]:
    config = _load()
    return [(name, config[name].get("type", "?")) for name in config.sections()]


def remote_details() -> list[dict[str, str]]:
    config = _load()
    items: list[dict[str, str]] = []
    for name in config.sections():
        sec = config[name]
        raw_dir = sec.get(DEFAULT_DIR_KEY)
        default_dir = clean_sync_dir(raw_dir) if raw_dir is not None else DEFAULT_SYNC_DIR
        items.append({
            "name": name,
            "type": sec.get("type", "?"),
            "default_dir": default_dir,
        })
    return items


def default_dir_for(name: str) -> str:
    config = _load()
    if name in config:
        raw_dir = config[name].get(DEFAULT_DIR_KEY)
        if raw_dir is not None:
            return clean_sync_dir(raw_dir)
    return DEFAULT_SYNC_DIR


def remote_subpath(remote_name: str, local_rel: str) -> str:
    """Map a workspace-relative path (e.g. 'ai-toolkit/output/run1') onto a remote's default_dir without doubling 'ai-toolkit/'."""
    base = default_dir_for(remote_name)
    rel = local_rel.strip().replace("\\", "/").strip("/")
    if not rel:
        return base
    if base and (base == "ai-toolkit" or base.endswith("/ai-toolkit")):
        if rel == "ai-toolkit":
            return base
        if rel.startswith("ai-toolkit/"):
            rel = rel[len("ai-toolkit/"):]
    return f"{base}/{rel}".strip("/") if base else rel


def set_remote(name: str, values: dict[str, str], default_dir: str | None = None):
    if not NAME_RE.match(name):
        raise ValueError("remote names use letters, digits, '_', '-' and '.'")
    config = _load()
    preserved_dir = config[name].get(DEFAULT_DIR_KEY) if name in config else None
    merged = {k: v for k, v in values.items() if v != ""}
    if default_dir is not None:
        merged[DEFAULT_DIR_KEY] = clean_sync_dir(default_dir)
    elif DEFAULT_DIR_KEY not in merged:
        merged[DEFAULT_DIR_KEY] = clean_sync_dir(preserved_dir) if preserved_dir is not None else DEFAULT_SYNC_DIR
    config[name] = merged
    _save(config)


def set_default_dir(name: str, default_dir: str):
    if not NAME_RE.match(name):
        raise ValueError("invalid remote name")
    config = _load()
    if name not in config:
        raise ValueError(f"remote {name!r} not found")
    config[name][DEFAULT_DIR_KEY] = clean_sync_dir(default_dir)
    _save(config)


def delete_remote(name: str):
    config = _load()
    if config.remove_section(name):
        _save(config)


def read_raw() -> str:
    path = config_path()
    return path.read_text() if path.exists() else ""


def write_raw(text: str):
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text.replace("\r\n", "\n"))
    tmp.chmod(0o600)
    tmp.replace(path)


def exclude_flags(
    skip_caches: bool = True,
    skip_run_bloat: bool = False,
    extra_excludes: str = "",
) -> list[str]:
    """Build rclone --exclude flags for AI Toolkit cache subfolders, run bloat, and user filters."""
    flags: list[str] = []
    seen: set[str] = set()

    def add(pat: str):
        p = pat.strip()
        if p and p not in seen:
            seen.add(p)
            flags.extend(["--exclude", p])

    if skip_caches:
        for pat in DEFAULT_EXCLUDE_PATTERNS:
            add(pat)
    if skip_run_bloat:
        for pat in RUN_BLOAT_EXCLUDE_PATTERNS:
            add(pat)
    for token in re.split(r"[\r\n,]+", extra_excludes or ""):
        raw = token.strip()
        if not raw:
            continue
        # Bare folder names like `_latent_cache` or `samples` exclude that directory at any depth
        if "/" not in raw and "*" not in raw and "?" not in raw and "." not in raw:
            add(f"{raw}/**")
            add(f"**/{raw}/**")
        elif raw.endswith("/"):
            trimmed = raw.strip("/")
            add(f"{trimmed}/**")
            add(f"**/{trimmed}/**")
        elif "/" not in raw and ("*" in raw or "." in raw):
            add(raw)
            add(f"**/{raw}")
        else:
            add(raw)
    return flags


def transfer_flags(remote: str) -> list[str]:
    """Per-backend rclone tuning flags for fast bulk dataset & checkpoint transfers."""
    kind = dict(remotes()).get(remote, "")
    if kind == "dropbox":
        # Dropbox enforces strict per-namespace write rate limits (~300s Retry-After lockouts when 64
        # streams hammer one folder); 16 transfers + 32-item sync batches avoids 429 stalls cleanly.
        return ["--transfers", "16", "--checkers", "16", "--dropbox-batch-mode", "sync", "--dropbox-batch-size", "32", "--dropbox-chunk-size", "128M"]
    if kind == "drive":
        # Google Drive caps file creation at ~2-3 files/s globally, so keep --transfers modest,
        # use large chunks for safetensors checkpoints, and use --fast-list to cut API calls.
        return ["--transfers", "8", "--checkers", "16", "--drive-chunk-size", "128M", "--fast-list"]
    if kind in ("s3", "b2"):
        return ["--transfers", "32", "--checkers", "32", "--fast-list"]
    return ["--transfers", "16", "--checkers", "16"]


def obscure(secret: str) -> str:
    """rclone's reversible obscuring, required for password fields such as sftp `pass`."""
    out = subprocess.run([rclone_bin(), "obscure", "-"], input=secret, capture_output=True, text=True, timeout=30)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or "rclone obscure failed")
    return out.stdout.strip()


class OAuthFlow:
    """One in-browser `rclone authorize` at a time (it needs the fixed port 53682)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.provider = ""
        self.name = ""
        self.default_dir = DEFAULT_SYNC_DIR
        self.client_id = ""
        self.client_secret = ""
        self.sign_in_url = ""
        self.local_url = ""
        self.token = ""
        self.output: list[str] = []
        self.error = ""
        self.started = 0.0

    def active(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def state_dict(self) -> dict:
        if not self.active() or not self.sign_in_url:
            return {"active": False}
        label = OAUTH_PROVIDERS.get(self.provider, {}).get("label", self.provider)
        return {
            "active": True,
            "provider": self.provider,
            "label": label,
            "name": self.name,
            "default_dir": self.default_dir,
            "sign_in_url": self.sign_in_url,
        }

    def _reader(self, proc: subprocess.Popen):
        collecting = False
        token_lines: list[str] = []
        for line in proc.stdout:
            line = line.rstrip("\n")
            self.output.append(line)
            del self.output[:-40]
            match = LOCAL_AUTH_RE.search(line)
            if match and not self.local_url:
                self.local_url = match.group(0)
            if line.strip() == PASTE_START:
                collecting = True
                token_lines = []
            elif line.strip() == PASTE_END and collecting:
                collecting = False
                self.token = "\n".join(token_lines).strip()
            elif collecting:
                token_lines.append(line)
        proc.wait()

    def _watchdog(self, proc: subprocess.Popen):
        deadline = time.time() + OAUTH_TIMEOUT
        while proc.poll() is None and time.time() < deadline:
            time.sleep(2)
        if proc.poll() is None:
            proc.terminate()
            self.error = "sign-in timed out"

    def start(self, provider: str, name: str, client_id: str = "", client_secret: str = "", default_dir: str = DEFAULT_SYNC_DIR):
        if provider not in OAUTH_PROVIDERS:
            raise ValueError(f"unsupported provider {provider!r}")
        if not NAME_RE.match(name):
            raise ValueError("remote names use letters, digits, '_', '-' and '.'")
        if bool(client_id) != bool(client_secret):
            raise ValueError("enter both client ID and client secret, or neither")
        with self.lock:
            self.cancel()
            cmd = [rclone_bin(), "authorize", provider]
            if client_id:
                cmd += [client_id, client_secret]
            cmd.append("--auth-no-open-browser")
            self.provider, self.name = provider, name
            self.default_dir = clean_sync_dir(default_dir)
            self.client_id, self.client_secret = client_id, client_secret
            self.sign_in_url = self.local_url = self.token = self.error = ""
            self.output = []
            self.started = time.time()
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         stdin=subprocess.DEVNULL, text=True)
            threading.Thread(target=self._reader, args=(self.proc,), daemon=True).start()
            threading.Thread(target=self._watchdog, args=(self.proc,), daemon=True).start()

            deadline = time.time() + 20
            while not self.local_url and self.proc.poll() is None and time.time() < deadline:
                time.sleep(0.2)
            if not self.local_url:
                self.error = "rclone did not start its sign-in listener: " + " | ".join(self.output[-5:])
                self.cancel()
                raise RuntimeError(self.error)
            parts = urlsplit(self.local_url)
            conn = http.client.HTTPConnection(OAUTH_HOST, OAUTH_PORT, timeout=10)
            try:
                conn.request("GET", f"{parts.path}?{parts.query}")
                resp = conn.getresponse()
                location = resp.getheader("Location", "")
            finally:
                conn.close()
            if resp.status not in (301, 302, 303, 307, 308) or not location.startswith("https://"):
                self.cancel()
                raise RuntimeError(f"unexpected reply from rclone's sign-in listener (HTTP {resp.status})")
            self.sign_in_url = location

    def finish(self, callback_url: str, default_dir: str | None = None) -> dict[str, str]:
        """Replay the provider's redirect against the pod's listener; returns the remote's config values."""
        with self.lock:
            if not self.active():
                raise RuntimeError("no sign-in is waiting; start again")
            parts = urlsplit(callback_url.strip())
            params = parse_qs(parts.query)
            if "error" in params:
                raise RuntimeError("the provider refused access: " + params["error"][0])
            if "code" not in params or "state" not in params:
                raise ValueError("that address has no code/state; paste the full address from the browser bar")
            conn = http.client.HTTPConnection(OAUTH_HOST, OAUTH_PORT, timeout=30)
            try:
                conn.request("GET", f"/?{parts.query}")
                resp = conn.getresponse()
                resp.read()
            finally:
                conn.close()
            if resp.status != 200:
                raise RuntimeError(f"rclone rejected the sign-in (HTTP {resp.status}); start again")
            deadline = time.time() + 60
            while not self.token and time.time() < deadline:
                if self.proc.poll() is not None and not self.token:
                    break
                time.sleep(0.3)
            if not self.token:
                raise RuntimeError("rclone did not return a token: " + " | ".join(self.output[-5:]))
            values = {"type": self.provider, "token": self.token}
            values.update(OAUTH_PROVIDERS[self.provider]["extra"])
            if self.client_id:
                values["client_id"] = self.client_id
                values["client_secret"] = self.client_secret
            name = self.name
            final_dir = clean_sync_dir(default_dir) if default_dir is not None else self.default_dir
            self.proc = None
        set_remote(name, values, default_dir=final_dir)
        return values

    def cancel(self):
        proc = self.proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        self.proc = None
