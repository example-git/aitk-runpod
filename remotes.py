"""rclone remote management for the Workspace Hub: config file edits and in-browser OAuth.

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

OAUTH_HOST = "127.0.0.1"
OAUTH_PORT = 53682
OAUTH_TIMEOUT = 15 * 60
NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]*$")
LOCAL_AUTH_RE = re.compile(r"http://127\.0\.0\.1:53682/auth\?state=[^\s\"']+")
PASTE_START = "Paste the following into your remote machine --->"
PASTE_END = "<---End paste"

OAUTH_PROVIDERS = {
    "drive": {"label": "Google Drive", "extra": {"scope": "drive"}},
    "dropbox": {"label": "Dropbox", "extra": {}},
    "box": {"label": "Box", "extra": {}},
}
S3_PROVIDERS = {
    "AWS": "Amazon S3",
    "Cloudflare": "Cloudflare R2",
    "Wasabi": "Wasabi",
    "Other": "Other S3-compatible",
}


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


def set_remote(name: str, values: dict[str, str]):
    if not NAME_RE.match(name):
        raise ValueError("remote names use letters, digits, '_', '-' and '.'")
    config = _load()
    config[name] = {k: v for k, v in values.items() if v != ""}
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


def obscure(secret: str) -> str:
    """rclone's reversible obscuring, required for password fields such as sftp `pass`."""
    out = subprocess.run(["rclone", "obscure", "-"], input=secret, capture_output=True, text=True, timeout=30)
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

    def start(self, provider: str, name: str, client_id: str = "", client_secret: str = ""):
        if provider not in OAUTH_PROVIDERS:
            raise ValueError(f"unsupported provider {provider!r}")
        if not NAME_RE.match(name):
            raise ValueError("remote names use letters, digits, '_', '-' and '.'")
        if bool(client_id) != bool(client_secret):
            raise ValueError("enter both client ID and client secret, or neither")
        with self.lock:
            self.cancel()
            cmd = ["rclone", "authorize", provider]
            if client_id:
                cmd += [client_id, client_secret]
            cmd.append("--auth-no-open-browser")
            self.provider, self.name = provider, name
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

    def finish(self, callback_url: str) -> dict[str, str]:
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
            self.proc = None
        set_remote(name, values)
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
