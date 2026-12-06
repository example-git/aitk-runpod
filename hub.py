#!/usr/bin/env python3
"""Workspace Hub: password-protected pages for files, datasets and cloud sync of the pod workspace.

Environment:
  ACCESS_PASSWORD           shared login password (start.sh generates one when unset)
  ACCESS_PASSWORD_GENERATED "1" when the password was generated, so it is printed to the log
  HUB_ROOT                  directory to expose (default /workspace)
  HUB_HOST / HUB_PORT       listen address (default 127.0.0.1:8686, behind nginx)
  HUB_BASE_PATH             public path prefix nginx serves the hub under (e.g. /hub)
  DATASETS_ROOT             dataset import destination (default: the toolkit's DATASETS_FOLDER setting)
  RCLONE_CONFIG             rclone config path (rclone's own variable)
"""

import configparser
import hashlib
import hmac
import html
import json
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from datetime import datetime
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

import dataset_import as datasets
import dataset_export
import pod
import remotes

OAUTH = remotes.OAuthFlow()

BLANK_PRESETS = {"", "none", "null", "unset", "<unset>", "<optional>", "<none>"}
UNRESOLVED_SECRET_RE = re.compile(r"^\$?\{\{\s*(?:RUNPOD_SECRET_)?[A-Za-z0-9_.\-]+\s*\}\}$")


def _clean_password() -> str:
    raw = os.environ.get("ACCESS_PASSWORD", "").strip()
    if raw.lower() in BLANK_PRESETS | {"auto", "random", "generate"} or UNRESOLVED_SECRET_RE.match(raw):
        return ""
    return raw


ROOT = Path(os.environ.get("HUB_ROOT", "/workspace")).resolve()
HOST = os.environ.get("HUB_HOST", "127.0.0.1")
PORT = int(os.environ.get("HUB_PORT", "8686"))
BASE_PATH = os.environ.get("HUB_BASE_PATH", "").rstrip("/")
PASSWORD = _clean_password() or secrets.token_urlsafe(18)
PASSWORD_GENERATED = os.environ.get("ACCESS_PASSWORD_GENERATED") == "1" or not _clean_password()
JOB_LOG_DIR = Path("/tmp/hub-jobs")
UPLOAD_DIR = ROOT / ".uploads"

SESSION_TTL = 7 * 24 * 3600
CHUNK = 1024 * 1024
MAX_FORM_BYTES = 1024 * 1024
CSRF_KEY = secrets.token_bytes(32)
REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]*$")

SESSIONS: dict[str, float] = {}
SESSIONS_LOCK = threading.Lock()
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()

CSS = """
body{font-family:system-ui,sans-serif;margin:0;background:#111;color:#ddd}
header{display:flex;gap:1.2em;align-items:center;padding:.7em 1.2em;background:#1c1c1c;border-bottom:1px solid #333}
header form{margin-left:auto}
main{padding:1em 1.2em}
a{color:#7ab7ff;text-decoration:none}a:hover{text-decoration:underline}
table{border-collapse:collapse;width:100%}
td,th{padding:.35em .6em;border-bottom:1px solid #2a2a2a;text-align:left;white-space:nowrap}
td.name{white-space:normal;word-break:break-all;width:100%}
th{color:#999;font-weight:500}
.muted{color:#888}.err{color:#ff7b7b}.ok{color:#7bd88f}
input,select,textarea,button{background:#1c1c1c;color:#ddd;border:1px solid #444;border-radius:4px;padding:.35em .5em;font:inherit}
button{cursor:pointer}button.danger{border-color:#a33}
fieldset{border:1px solid #333;border-radius:6px;margin:0 0 1.2em;padding:.8em 1em}
label{display:block;margin:.4em 0}
pre{background:#0b0b0b;border:1px solid #333;padding:.8em;overflow:auto;max-height:70vh;white-space:pre-wrap}
.crumbs a{margin:0 .15em}.actions a{margin-right:.8em}
"""


def esc(value) -> str:
    return html.escape(str(value), quote=True)


def url_path(rel: str) -> str:
    return quote(rel, safe="/")


def human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024 or unit == "TB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} TB"


def resolve_rel(rel: str) -> Path | None:
    try:
        candidate = (ROOT / rel.strip("/")).resolve()
    except (OSError, ValueError):
        return None
    if candidate == ROOT or candidate.is_relative_to(ROOT):
        return candidate
    return None


def rel_of(path: Path) -> str:
    return "" if path == ROOT else path.relative_to(ROOT).as_posix()


LOCAL_LINK_RE = re.compile(r'((?:href|action|src)=")/(?!/|~/)')


def with_base(location: str) -> str:
    """Hub-local absolute path -> public path; '/~/x' addresses '/x' outside the hub."""
    if location.startswith("/~/"):
        return location[2:]
    if location.startswith("/") and not location.startswith("//"):
        return BASE_PATH + location
    return location


def rebase_html(body: str) -> str:
    body = LOCAL_LINK_RE.sub(lambda m: m.group(1) + BASE_PATH + "/", body)
    return body.replace('="/~/', '="/')


def safe_next(value: str) -> str:
    """A same-origin path to return to after login, else the dashboard."""
    if (
        value.startswith("/")
        and not value.startswith("//")
        and "\\" not in value
        and value not in ("/favicon.ico", "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png")
    ):
        return value
    return "/"


def gpu_status() -> list[dict]:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    gpus = []
    for line in out.stdout.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) == 5:
            name, util, used, total, temp = parts
            gpus.append({"name": name, "util": util, "mem_used": used, "mem_total": total, "temp": temp})
    return gpus


def csrf_for(session: str) -> str:
    return hmac.new(CSRF_KEY, session.encode(), hashlib.sha256).hexdigest()


def list_remotes() -> list[str]:
    try:
        out = subprocess.run(["rclone", "listremotes"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [line.strip().rstrip(":") for line in out.stdout.splitlines() if line.strip()]


class StreamWriter:
    """Write-only file object; zipfile switches to data-descriptor mode for unseekable output."""

    def __init__(self, wfile):
        self.wfile = wfile

    def write(self, data):
        self.wfile.write(data)
        return len(data)

    def flush(self):
        self.wfile.flush()


def start_job(kind: str, summary: str, work) -> str:
    """Run a command list or a callable(log, cancelled) in the background with a log file."""
    job_id = secrets.token_hex(4)
    JOB_LOG_DIR.mkdir(parents=True, exist_ok=True)
    job = {
        "id": job_id,
        "kind": kind,
        "summary": summary,
        "status": "running",
        "started": time.time(),
        "ended": None,
        "log": JOB_LOG_DIR / f"{job_id}.log",
        "proc": None,
        "cancel": threading.Event(),
    }
    with JOBS_LOCK:
        JOBS[job_id] = job
    target = run_command_job if isinstance(work, list) else run_function_job
    threading.Thread(target=target, args=(job, work), daemon=True).start()
    return job_id


def run_command_job(job: dict, cmd: list[str]):
    with open(job["log"], "ab") as log:
        log.write(("$ " + " ".join(cmd) + "\n").encode())
        log.flush()
        try:
            proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        except OSError as exc:
            log.write(f"failed to start: {exc}\n".encode())
            job["status"] = "failed to start"
            job["ended"] = time.time()
            return
        job["proc"] = proc
        code = proc.wait()
    job["status"] = "done" if code == 0 else ("stopped" if job["cancel"].is_set() else f"exit {code}")
    job["ended"] = time.time()


class JobContext:
    def __init__(self, job: dict, log_file):
        self.job = job
        self.log_file = log_file

    def log(self, line: str):
        self.log_file.write(line + "\n")
        self.log_file.flush()

    def cancelled(self) -> bool:
        return self.job["cancel"].is_set()

    def run(self, cmd: list[str]):
        """Run a command with its output in the job log; raises on failure or stop."""
        self.log("$ " + " ".join(cmd))
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True)
        self.job["proc"] = proc
        try:
            for line in proc.stdout:
                self.log(line.rstrip("\n"))
            code = proc.wait()
        finally:
            self.job["proc"] = None
        if self.cancelled():
            raise datasets.ImportCancelled()
        if code != 0:
            raise RuntimeError(f"{cmd[0]} exited with {code}")


def run_function_job(job: dict, fn):
    with open(job["log"], "a", encoding="utf-8") as log:
        ctx = JobContext(job, log)
        try:
            fn(ctx)
            job["status"] = "done"
        except datasets.ImportCancelled:
            ctx.log("stopped")
            job["status"] = "stopped"
        except Exception as exc:
            ctx.log(f"error: {exc}")
            job["status"] = "failed"
    job["ended"] = time.time()


def check_remote(remote: str) -> str | None:
    """None when the remote answers a listing, else the error text."""
    try:
        out = subprocess.run(
            ["rclone", "lsf", "--max-depth", "1", "--dirs-only", f"{remote}:"],
            capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    if out.returncode != 0:
        lines = [l for l in out.stderr.strip().splitlines() if l.strip()]
        return lines[-1] if lines else f"rclone exited with {out.returncode}"
    return None


def parse_multipart(rfile, length: int, boundary: bytes, file_dest: Path) -> tuple[dict[str, str], str | None]:
    """Stream a multipart body; text fields go to a dict, the single file part to file_dest.

    Returns (fields, uploaded filename or None).
    """
    delimiter = b"\r\n--" + boundary
    remaining = length
    buf = b"\r\n"

    def fill() -> bool:
        nonlocal buf, remaining
        if remaining <= 0:
            return False
        chunk = rfile.read(min(CHUNK, remaining))
        if not chunk:
            remaining = 0
            return False
        remaining -= len(chunk)
        buf += chunk
        return True

    while delimiter not in buf:
        if not fill():
            raise ValueError("malformed multipart body")
    buf = buf[buf.index(delimiter) + len(delimiter):]

    fields: dict[str, str] = {}
    filename = None
    while True:
        while len(buf) < 2 and fill():
            pass
        if buf.startswith(b"--"):
            break
        while b"\r\n\r\n" not in buf:
            if not fill() or len(buf) > 64 * 1024:
                raise ValueError("malformed multipart headers")
        header_blob, buf = buf.split(b"\r\n\r\n", 1)
        headers = header_blob.decode("utf-8", errors="replace")
        disposition = next((h for h in headers.split("\r\n") if h.lower().startswith("content-disposition:")), "")
        name_match = re.search(r'\bname="([^"]*)"', disposition)
        file_match = re.search(r'\bfilename="([^"]*)"', disposition)
        field_name = name_match.group(1) if name_match else ""

        out = None
        value = bytearray()
        if file_match is not None:
            if filename is not None:
                raise ValueError("only one file per upload")
            filename = file_match.group(1)
            out = open(file_dest, "wb")
        try:
            while True:
                idx = buf.find(delimiter)
                if idx >= 0:
                    data, buf = buf[:idx], buf[idx + len(delimiter):]
                else:
                    # hold back enough bytes that a delimiter split across reads is still found
                    cut = max(0, len(buf) - len(delimiter))
                    data, buf = buf[:cut], buf[cut:]
                if out is not None:
                    out.write(data)
                else:
                    value += data
                    if len(value) > MAX_FORM_BYTES:
                        raise ValueError("form field too large")
                if idx >= 0:
                    break
                if not fill():
                    raise ValueError("multipart body ended early")
        finally:
            if out is not None:
                out.close()
        if out is None and field_name:
            fields[field_name] = value.decode("utf-8", errors="replace")
    return fields, filename


class Handler(BaseHTTPRequestHandler):
    server_version = "workspace-hub"
    sys_version = ""

    def log_message(self, fmt, *args):
        sys.stdout.write(f"[hub] {self.address_string()} {fmt % args}\n")

    # ---------------------------------------------------------------- helpers

    def session(self) -> str | None:
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            return None
        morsel = cookie.get("hub_session")
        if not morsel:
            return None
        token = morsel.value
        with SESSIONS_LOCK:
            expires = SESSIONS.get(token)
            if expires is None or expires < time.time():
                SESSIONS.pop(token, None)
                return None
        return token

    def secure_cookie(self) -> bool:
        proto = self.headers.get("X-Forwarded-Proto", "").lower()
        host = self.headers.get("Host", "").split(":")[0].lower()
        return proto == "https" or host.endswith(".proxy.runpod.net")

    def security_headers(self):
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")

    def send_json(self, payload, status: int = 200):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.security_headers()
        self.end_headers()
        self.wfile.write(data)

    def send_html(self, body: str, status: int = 200, extra_headers: dict | None = None):
        data = rebase_html(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; form-action 'self'")
        self.security_headers()
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, location: str, extra_headers: dict | None = None):
        self.send_response(303)
        self.send_header("Location", with_base(location))
        self.send_header("Content-Length", "0")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def page(self, title: str, body: str, session: str | None, refresh: int | None = None) -> str:
        nav = ""
        if session:
            nav = (
                '<a href="/~/">Dashboard</a><a href="/~/dashboard">AI Toolkit</a>'
                '<a href="/browse/">Files</a><a href="/datasets">Datasets</a><a href="/sync">Cloud sync</a>'
                '<a href="/remotes">Remotes</a><a href="/pod">Pod</a>'
                f'<form method="post" action="/logout"><input type="hidden" name="csrf" value="{csrf_for(session)}">'
                '<button>Log out</button></form>'
            )
        meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
        return (
            '<!doctype html><html><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"{meta}<title>{esc(title)} · Workspace Hub</title><style>{CSS}</style></head>"
            f"<body><header><strong>Workspace Hub</strong>{nav}</header><main>{body}</main></body></html>"
        )

    def read_form(self) -> dict[str, str] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if length > MAX_FORM_BYTES:
            return None
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        self.form_lists = parse_qs(raw, keep_blank_values=True)
        return {k: v[0] for k, v in self.form_lists.items()}

    # ---------------------------------------------------------------- routing

    def do_GET(self):
        try:
            self.route_get()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        try:
            self.route_post()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def route_get(self):
        url = urlsplit(self.path)
        path = unquote(url.path)
        query = parse_qs(url.query)
        if path == "/login":
            return self.send_html(self.login_page("", safe_next(query.get("next", ["/"])[0])))
        if path == "/auth":
            # nginx auth_request: 204 lets the request through, 401 sends it to the login page
            self.send_response(204 if self.session() else 401)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        session = self.session()
        if not session:
            return self.redirect("/login")
        if path == "/api/status":
            return self.status(session)
        if path == "/logout":
            body = (
                "<h3>Log out?</h3>"
                f'<form method="post" action="/logout"><input type="hidden" name="csrf" value="{csrf_for(session)}">'
                "<button>Log out</button></form>"
            )
            return self.send_html(self.page("Log out", body, session))
        if path == "/":
            return self.redirect("/browse/")
        if path.startswith("/browse/") or path == "/browse":
            return self.browse(path[len("/browse/"):], session)
        if path.startswith("/dl/"):
            return self.download(path[len("/dl/"):], inline="inline" in query)
        if path.startswith("/zip/") or path == "/zip":
            return self.zip_dir(path[len("/zip/"):])
        if path == "/sync":
            return self.sync_page(session, query.get("path", [""])[0], "")
        if path.startswith("/jobs/"):
            return self.job_page(path[len("/jobs/"):], session)
        if path == "/remotes":
            return self.remotes_page(session, "")
        if path == "/pod":
            return self.pod_page(session, "")
        if path == "/datasets":
            return self.datasets_page(session, "")
        if path == "/datasets/plan":
            return self.dataset_plan_page(session, {k: v[0] for k, v in query.items()})
        if path == "/datasets/export":
            return self.dataset_export_page(session, query)
        if path == "/datasets/export.zip":
            return self.dataset_export_download(query)
        self.send_error(404)

    def route_post(self):
        path = urlsplit(self.path).path
        if path == "/datasets/upload":
            session = self.session()
            if not session:
                return self.redirect("/login")
            return self.dataset_upload(session)
        form = self.read_form()
        if form is None:
            return self.send_error(413)
        if path == "/login":
            return self.login(form)
        session = self.session()
        if not session:
            return self.redirect("/login")
        if not hmac.compare_digest(form.get("csrf", ""), csrf_for(session)):
            return self.send_error(403, "bad csrf token")
        if path == "/logout":
            with SESSIONS_LOCK:
                SESSIONS.pop(session, None)
            cookie = "hub_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
            if self.secure_cookie():
                cookie += "; Secure"
            return self.redirect("/login", {"Set-Cookie": cookie})
        if path == "/sync/run":
            return self.start_transfer(form, session)
        if path.startswith("/jobs/stop/"):
            return self.stop_job(path[len("/jobs/stop/"):])
        if path == "/datasets/import":
            return self.dataset_import(form, session)
        if path == "/datasets/export":
            return self.dataset_export_start(form, session)
        if path.startswith("/remotes/"):
            return self.remotes_post(path[len("/remotes/"):], form, session)
        if path.startswith("/pod/"):
            return self.pod_action(path[len("/pod/"):], session)
        self.send_error(404)

    # ---------------------------------------------------------------- auth

    def login_page(self, error: str, next_path: str = "/") -> str:
        err = f'<p class="err">{esc(error)}</p>' if error else ""
        body = (
            f"<h2>Log in</h2>{err}"
            '<form method="post" action="/login">'
            f'<input type="hidden" name="next" value="{esc(next_path)}">'
            '<label>Password <input type="password" name="password" autofocus required></label>'
            "<button>Log in</button></form>"
            '<p class="muted">One password for the dashboard, AI Toolkit and the Workspace Hub.</p>'
        )
        return self.page("Log in", body, None)

    def login(self, form: dict[str, str]):
        next_path = safe_next(form.get("next", "/"))
        if not hmac.compare_digest(form.get("password", "").encode(), PASSWORD.encode()):
            time.sleep(1)
            return self.send_html(self.login_page("Wrong password", next_path), 401)
        token = secrets.token_urlsafe(32)
        now = time.time()
        with SESSIONS_LOCK:
            for key in [k for k, exp in SESSIONS.items() if exp < now]:
                del SESSIONS[key]
            SESSIONS[token] = now + SESSION_TTL
        cookie = f"hub_session={token}; Path=/; Max-Age={SESSION_TTL}; HttpOnly; SameSite=Lax"
        if self.secure_cookie():
            cookie += "; Secure"
        self.redirect("/~" + next_path, {"Set-Cookie": cookie})

    def status(self, session: str):
        usage = shutil.disk_usage(ROOT)
        with JOBS_LOCK:
            jobs = [
                {"id": j["id"], "kind": j["kind"], "summary": j["summary"], "status": j["status"]}
                for j in sorted(JOBS.values(), key=lambda j: j["started"], reverse=True)[:10]
            ]
        self.send_json({
            "workspace": {"path": str(ROOT), "free": usage.free, "total": usage.total},
            "gpus": gpu_status(),
            "jobs": jobs,
            "base": BASE_PATH,
            "pod": pod.info(),
            "remotes": [name for name, _type in remotes.remotes()],
        })

    # ---------------------------------------------------------------- files

    def browse(self, rel: str, session: str):
        target = resolve_rel(rel)
        if target is None or not target.exists():
            return self.send_error(404)
        if target.is_file():
            return self.redirect("/dl/" + url_path(rel_of(target)) + "?inline=1")

        rel_dir = rel_of(target)
        crumbs = ['<a href="/browse/">workspace</a>']
        acc = ""
        for part in rel_dir.split("/") if rel_dir else []:
            acc = f"{acc}/{part}" if acc else part
            crumbs.append(f'<a href="/browse/{url_path(acc)}/">{esc(part)}</a>')

        rows = []
        if rel_dir:
            parent = rel_of(target.parent)
            rows.append(f'<tr><td class="name"><a href="/browse/{url_path(parent)}">..</a></td><td></td><td></td><td></td></tr>')
        try:
            entries = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except PermissionError:
            entries = []
        for entry in entries:
            try:
                stat = entry.stat()
            except OSError:
                continue
            entry_rel = rel_dir + "/" + entry.name if rel_dir else entry.name
            href = url_path(entry_rel)
            mtime = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M")
            if entry.is_dir():
                rows.append(
                    f'<tr><td class="name"><a href="/browse/{href}/">{esc(entry.name)}/</a></td><td class="muted">dir</td>'
                    f'<td class="muted">{mtime}</td><td class="actions"><a href="/zip/{href}">zip</a>'
                    f'<a href="/sync?path={quote(entry_rel)}">sync</a></td></tr>'
                )
            else:
                import_link = (
                    f'<a href="/datasets/plan?path={quote(entry_rel)}">import dataset</a>'
                    if entry.name.lower().endswith(".zip")
                    else ""
                )
                rows.append(
                    f'<tr><td class="name"><a href="/dl/{href}?inline=1">{esc(entry.name)}</a></td>'
                    f"<td>{human_size(stat.st_size)}</td><td class=\"muted\">{mtime}</td>"
                    f'<td class="actions"><a href="/dl/{href}">download</a>{import_link}</td></tr>'
                )

        usage = shutil.disk_usage(target)
        body = (
            f'<p class="crumbs">{" / ".join(crumbs)}</p>'
            f'<p class="actions"><a href="/zip/{url_path(rel_dir)}">Download this folder as zip</a>'
            f'<a href="/sync?path={quote(rel_dir)}">Sync this folder</a>'
            f'<span class="muted">{human_size(usage.free)} free of {human_size(usage.total)}</span></p>'
            "<table><tr><th>Name</th><th>Size</th><th>Modified</th><th></th></tr>"
            + "".join(rows)
            + "</table>"
        )
        self.send_html(self.page(rel_dir or "workspace", body, session))

    def download(self, rel: str, inline: bool):
        target = resolve_rel(rel)
        if target is None or not target.is_file():
            return self.send_error(404)
        size = target.stat().st_size
        start, end, status = 0, size - 1, 200

        match = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "").strip())
        if match and size > 0 and (match.group(1) or match.group(2)):
            if match.group(1):
                start = int(match.group(1))
                if match.group(2):
                    end = min(int(match.group(2)), size - 1)
            else:
                start = max(0, size - int(match.group(2)))
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206

        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if inline and ctype.startswith("text/"):
            ctype = "text/plain; charset=utf-8"
        elif inline and (ctype == "image/svg+xml" or not ctype.startswith(("image/", "video/", "audio/"))):
            inline = False
        if not inline:
            ctype = "application/octet-stream"

        self.send_response(status)
        self.send_header("Content-Type", ctype)
        disposition = "inline" if inline else "attachment"
        self.send_header("Content-Disposition", f"{disposition}; filename*=UTF-8''{quote(target.name)}")
        self.send_header("Content-Security-Policy", "sandbox")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1 if size else 0))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.security_headers()
        self.end_headers()

        remaining = end - start + 1 if size else 0
        with target.open("rb") as handle:
            handle.seek(start)
            while remaining > 0:
                chunk = handle.read(min(CHUNK, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def zip_dir(self, rel: str):
        target = resolve_rel(rel)
        if target is None or not target.is_dir():
            return self.send_error(404)
        base = target.name or "workspace"

        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(base)}.zip")
        self.send_header("Connection", "close")
        self.security_headers()
        self.end_headers()
        self.close_connection = True

        # Stored, not deflated: images and safetensors barely compress and this keeps it disk-speed.
        with zipfile.ZipFile(StreamWriter(self.wfile), "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            for dirpath, dirnames, filenames in os.walk(target):
                dirnames.sort()
                current = Path(dirpath)
                for name in sorted(filenames):
                    file_path = current / name
                    real = resolve_rel(rel_of(file_path))
                    if real is None or not real.is_file():
                        continue
                    arcname = f"{base}/{file_path.relative_to(target).as_posix()}"
                    try:
                        archive.write(real, arcname)
                    except OSError as exc:
                        sys.stdout.write(f"[hub] zip skipped {file_path}: {exc}\n")

    # ---------------------------------------------------------------- rclone

    def sync_page(self, session: str, local_path: str, message: str):
        csrf = csrf_for(session)
        remotes = list_remotes()
        remote_list = ", ".join(esc(r) for r in remotes) or '<span class="muted">none configured</span>'
        options = "".join(f'<option value="{esc(r)}">' for r in remotes)

        with JOBS_LOCK:
            jobs = sorted((j for j in JOBS.values() if j["kind"] == "sync"), key=lambda j: j["started"], reverse=True)
        jobs_html = self.jobs_table(jobs, "Transfer", "No transfers yet.")
        msg = f"<p>{message}</p>" if message else ""

        body = f"""{msg}
<fieldset><legend>Transfer</legend>
<form method="post" action="/sync/run">
<input type="hidden" name="csrf" value="{csrf}">
<label>Direction <select name="direction">
<option value="push">workspace &rarr; remote</option>
<option value="pull">remote &rarr; workspace</option></select></label>
<label>Mode <select name="mode">
<option value="copy">copy (never deletes)</option>
<option value="sync">sync (makes destination identical, deletes extra files there)</option></select></label>
<label>Workspace path <input name="local" size="60" value="{esc(local_path)}" placeholder="ai-toolkit/output/my_lora"></label>
<label>Remote <input name="remote" list="remotes" required placeholder="gdrive"></label>
<datalist id="remotes">{options}</datalist>
<label>Remote path <input name="remote_path" size="60" placeholder="ai-toolkit/output/my_lora"></label>
<button>Start</button></form></fieldset>

<fieldset><legend>Transfers</legend>{jobs_html}</fieldset>

<fieldset><legend>Remotes</legend>
<p>Configured: {remote_list} &middot; <a href="/remotes">manage remotes</a></p>
</fieldset>"""
        self.send_html(self.page("Cloud sync", body, session))

    def start_transfer(self, form: dict[str, str], session: str):
        mode = form.get("mode", "copy")
        direction = form.get("direction", "push")
        remote = form.get("remote", "").strip().rstrip(":")
        remote_path = form.get("remote_path", "").strip().lstrip("/")
        local_rel = form.get("local", "").strip()
        if mode not in ("copy", "sync") or direction not in ("push", "pull"):
            return self.sync_page(session, local_rel, '<span class="err">Invalid mode or direction.</span>')
        if not REMOTE_NAME_RE.match(remote):
            return self.sync_page(session, local_rel, '<span class="err">Invalid remote name.</span>')
        local = resolve_rel(local_rel)
        if local is None:
            return self.sync_page(session, local_rel, '<span class="err">Workspace path is outside the workspace.</span>')
        if direction == "push" and not local.exists():
            return self.sync_page(session, local_rel, '<span class="err">Workspace path does not exist.</span>')
        if direction == "pull":
            local.mkdir(parents=True, exist_ok=True)

        remote_spec = f"{remote}:{remote_path}"
        src, dst = (str(local), remote_spec) if direction == "push" else (remote_spec, str(local))
        if direction == "push" and local.is_file():
            cmd = ["rclone", "copyto", src, f"{remote}:{remote_path or local.name}"]
        else:
            cmd = ["rclone", mode, src, dst]
        cmd += ["--stats", "10s", "--stats-one-line", "--stats-log-level", "NOTICE"]

        job_id = start_job("sync", f"{mode} {cmd[2]} -> {cmd[3]}", cmd)
        self.redirect(f"/jobs/{job_id}")

    def jobs_table(self, jobs: list[dict], label: str, empty: str) -> str:
        rows = "".join(
            f'<tr><td><a href="/jobs/{j["id"]}">{j["id"]}</a></td><td class="name">{esc(j["summary"])}</td>'
            f'<td>{esc(j["status"])}</td><td class="muted">{datetime.fromtimestamp(j["started"]).strftime("%H:%M:%S")}</td></tr>'
            for j in jobs
        )
        if not rows:
            return f'<p class="muted">{esc(empty)}</p>'
        return f"<table><tr><th>Job</th><th>{esc(label)}</th><th>Status</th><th>Started</th></tr>{rows}</table>"

    def job_page(self, job_id: str, session: str):
        job = JOBS.get(job_id)
        if not job:
            return self.send_error(404)
        try:
            with open(job["log"], "rb") as log:
                log.seek(0, os.SEEK_END)
                size = log.tell()
                log.seek(max(0, size - 64 * 1024))
                tail = log.read().decode("utf-8", errors="replace")
        except OSError:
            tail = ""
        running = job["status"] == "running"
        stop = (
            f'<form method="post" action="/jobs/stop/{job_id}"><input type="hidden" name="csrf" value="{csrf_for(session)}">'
            '<button class="danger">Stop</button></form>'
            if running
            else ""
        )
        css_class = "ok" if job["status"] == "done" else ("" if running else "err")
        back = '<a href="/datasets">&larr; Datasets</a>' if job["kind"] == "dataset" else '<a href="/sync">&larr; Cloud sync</a>'
        body = (
            f'<p>{back}</p><h3>{esc(job["summary"])}</h3>'
            f'<p>Status: <span class="{css_class}">{esc(job["status"])}</span></p>{stop}<pre>{esc(tail)}</pre>'
        )
        self.send_html(self.page(f"Job {job_id}", body, session, refresh=5 if running else None))

    def stop_job(self, job_id: str):
        job = JOBS.get(job_id)
        if not job:
            return self.send_error(404)
        job["cancel"].set()
        proc = job.get("proc")
        if proc and proc.poll() is None:
            proc.terminate()
        self.redirect(f"/jobs/{job_id}")

    # ---------------------------------------------------------------- remotes

    def remotes_page(self, session: str, message: str):
        csrf = csrf_for(session)
        hidden = f'<input type="hidden" name="csrf" value="{csrf}">'
        configured = remotes.remotes()
        rows = "".join(
            f'<tr><td>{esc(name)}</td><td class="muted">{esc(kind)}</td><td class="actions">'
            f'<form method="post" action="/remotes/test" style="display:inline">{hidden}<input type="hidden" name="name" value="{esc(name)}"><button>Test</button></form> '
            f'<form method="post" action="/remotes/delete" style="display:inline">{hidden}<input type="hidden" name="name" value="{esc(name)}"><button class="danger">Delete</button></form>'
            f'</td></tr>'
            for name, kind in configured
        )
        table = f"<table><tr><th>Name</th><th>Type</th><th></th></tr>{rows}</table>" if rows else '<p class="muted">No remotes yet.</p>'

        provider_options = "".join(f'<option value="{k}">{esc(v["label"])}</option>' for k, v in remotes.OAUTH_PROVIDERS.items())
        if OAUTH.active() and OAUTH.sign_in_url:
            label = remotes.OAUTH_PROVIDERS[OAUTH.provider]["label"]
            oauth_html = f"""<p>Connecting <strong>{esc(label)}</strong> as <code>{esc(OAUTH.name)}</code>.</p>
<ol>
<li><a href="{esc(OAUTH.sign_in_url)}" target="_blank" rel="noopener noreferrer">Open the {esc(label)} sign-in page</a> and allow access.</li>
<li>The browser then lands on an address starting with <code>http://127.0.0.1:53682/</code> that fails to load. That is expected:
copy the whole address from the address bar and paste it here.</li>
</ol>
<form method="post" action="/remotes/oauth-finish">{hidden}
<label>Address <input name="callback" size="90" required placeholder="http://127.0.0.1:53682/?state=...&amp;code=..."></label>
<button>Finish</button></form>
<form method="post" action="/remotes/oauth-cancel">{hidden}<button class="danger">Cancel</button></form>"""
        else:
            oauth_html = f"""<form method="post" action="/remotes/oauth-start">{hidden}
<label>Service <select name="provider">{provider_options}</select></label>
<label>Remote name <input name="name" required placeholder="gdrive"></label>
<details><summary>Own OAuth client (optional)</summary>
<p class="muted">rclone's shared Google Drive client is being rate limited; your own Google Cloud OAuth client avoids that.
Use redirect URI <code>http://127.0.0.1:53682/</code>.</p>
<label>Client ID <input name="client_id" size="60"></label>
<label>Client secret <input name="client_secret" size="60"></label></details>
<button>Sign in</button></form>"""

        s3_options = "".join(f'<option value="{k}">{esc(v)}</option>' for k, v in remotes.S3_PROVIDERS.items())
        raw = remotes.read_raw()
        msg = f"<p>{message}</p>" if message else ""
        body = f"""{msg}
<fieldset><legend>Remotes</legend>{table}
<p class="muted">Config: <code>{esc(remotes.config_path())}</code> (on the workspace volume, so remotes survive pod restarts).</p></fieldset>

<fieldset><legend>Google Drive, Dropbox, Box</legend>{oauth_html}</fieldset>

<fieldset><legend>S3-compatible (S3, R2, Wasabi, MinIO...)</legend>
<form method="post" action="/remotes/s3">{hidden}
<label>Remote name <input name="name" required placeholder="r2"></label>
<label>Provider <select name="provider">{s3_options}</select></label>
<label>Access key ID <input name="access_key_id" size="50" required></label>
<label>Secret access key <input type="password" name="secret_access_key" size="50" required></label>
<label>Region <input name="region" placeholder="auto / us-east-1"></label>
<label>Endpoint <input name="endpoint" size="60" placeholder="https://&lt;account&gt;.r2.cloudflarestorage.com (empty for AWS)"></label>
<button>Save</button></form></fieldset>

<fieldset><legend>Backblaze B2</legend>
<form method="post" action="/remotes/b2">{hidden}
<label>Remote name <input name="name" required placeholder="b2"></label>
<label>Key ID <input name="account" size="50" required></label>
<label>Application key <input type="password" name="key" size="50" required></label>
<button>Save</button></form></fieldset>

<fieldset><legend>SFTP (your own server or NAS)</legend>
<form method="post" action="/remotes/sftp">{hidden}
<label>Remote name <input name="name" required placeholder="nas"></label>
<label>Host <input name="host" required></label>
<label>Port <input name="port" value="22" size="6"></label>
<label>User <input name="user" required></label>
<label>Password <input type="password" name="password"></label>
<label>Private key (PEM, instead of a password) <textarea name="key_pem" rows="4" cols="70"></textarea></label>
<button>Save</button></form></fieldset>

<fieldset><legend>Token from <code>rclone authorize</code></legend>
<form method="post" action="/remotes/token">{hidden}
<label>Remote name <input name="name" required></label>
<label>Type <input name="type" required placeholder="drive, dropbox, onedrive, box, pcloud..."></label>
<label>Token JSON <textarea name="token" rows="3" cols="70" required></textarea></label>
<button>Save</button></form></fieldset>

<fieldset><legend>rclone.conf</legend>
<details><summary>Edit the whole file</summary>
<form method="post" action="/remotes/raw">{hidden}
<textarea name="config" rows="16" cols="90">{esc(raw)}</textarea><br>
<button class="danger">Save rclone.conf</button></form></details></fieldset>"""
        self.send_html(self.page("Remotes", body, session))

    def remotes_post(self, action: str, form: dict[str, str], session: str):
        name = form.get("name", "").strip()
        try:
            if action == "test":
                error = check_remote(name) if remotes.NAME_RE.match(name) else "invalid remote name"
                if error:
                    return self.remotes_page(session, f'<span class="err">{esc(name)}: {esc(error)}</span>')
                return self.remotes_page(session, f'<span class="ok">{esc(name)} is reachable.</span>')
            if action == "delete":
                remotes.delete_remote(name)
                return self.remotes_page(session, f'<span class="ok">Deleted {esc(name)}.</span>')
            if action == "oauth-start":
                OAUTH.start(form.get("provider", ""), name, form.get("client_id", "").strip(), form.get("client_secret", "").strip())
                return self.redirect("/remotes")
            if action == "oauth-finish":
                remote = OAUTH.name
                values = OAUTH.finish(form.get("callback", ""))
                error = check_remote(remote)
                state = f'<span class="err">saved, but the test listing failed: {esc(error)}</span>' if error else '<span class="ok">connected and reachable.</span>'
                return self.remotes_page(session, f'Remote <code>{esc(remote)}</code> ({esc(values["type"])}) {state}')
            if action == "oauth-cancel":
                OAUTH.cancel()
                return self.redirect("/remotes")
            if action == "s3":
                provider = form.get("provider", "")
                if provider not in remotes.S3_PROVIDERS:
                    raise ValueError("unknown S3 provider")
                remotes.set_remote(name, {
                    "type": "s3",
                    "provider": provider,
                    "access_key_id": form.get("access_key_id", "").strip(),
                    "secret_access_key": form.get("secret_access_key", "").strip(),
                    "region": form.get("region", "").strip(),
                    "endpoint": form.get("endpoint", "").strip(),
                })
            elif action == "b2":
                remotes.set_remote(name, {"type": "b2", "account": form.get("account", "").strip(), "key": form.get("key", "").strip()})
            elif action == "sftp":
                values = {
                    "type": "sftp",
                    "host": form.get("host", "").strip(),
                    "port": form.get("port", "").strip(),
                    "user": form.get("user", "").strip(),
                }
                if not values["host"] or not values["user"]:
                    raise ValueError("host and user are required")
                password, key_pem = form.get("password", ""), form.get("key_pem", "").strip()
                if not password and not key_pem:
                    raise ValueError("enter a password or a private key")
                if password:
                    values["pass"] = remotes.obscure(password)
                if key_pem:
                    values["key_pem"] = key_pem.replace("\r\n", "\n").replace("\n", "\\n")
                remotes.set_remote(name, values)
            elif action == "token":
                kind = form.get("type", "").strip()
                if not re.fullmatch(r"[a-z0-9]+", kind):
                    raise ValueError("type is an rclone backend name such as drive or dropbox")
                token = json.dumps(json.loads(form.get("token", "")), separators=(",", ":"))
                values = {"type": kind, "token": token}
                if kind == "drive":
                    values["scope"] = "drive"
                remotes.set_remote(name, values)
            elif action == "raw":
                remotes.write_raw(form.get("config", ""))
                return self.remotes_page(session, '<span class="ok">rclone.conf saved.</span>')
            else:
                return self.send_error(404)
        except json.JSONDecodeError:
            return self.remotes_page(session, '<span class="err">Token is not valid JSON.</span>')
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            return self.remotes_page(session, f'<span class="err">{esc(exc)}</span>')
        error = check_remote(name)
        if error:
            return self.remotes_page(session, f'<span class="err">Saved {esc(name)}, but the test listing failed: {esc(error)}</span>')
        self.remotes_page(session, f'<span class="ok">Saved {esc(name)}; it is reachable.</span>')

    # ---------------------------------------------------------------- pod

    def pod_page(self, session: str, message: str):
        info = pod.info()
        hidden = f'<input type="hidden" name="csrf" value="{csrf_for(session)}">'
        rows = [
            ("Pod", info["pod_id"] or "not on RunPod"),
            ("Data center", info["datacenter"]),
            ("Host", info["hostname"]),
            ("GPUs / CPUs", f'{info["gpu_count"] or "?"} / {info["cpu_count"] or "?"}'),
            ("CUDA / PyTorch", f'{info["cuda_version"] or "?"} / {info["pytorch_version"] or "?"}'),
            ("Public IP", info["public_ip"] or "none (proxy only)"),
            ("TCP ports", ", ".join(f"{k} → {v}" for k, v in info["tcp_ports"].items()) or "none"),
            ("Network volume", info["volume_id"] or "none: /workspace is this pod's own volume and is deleted with the pod"),
            ("SSH keys", str(info["ssh_keys"])),
        ]
        table = "".join(f"<tr><th>{esc(k)}</th><td>{esc(v)}</td></tr>" for k, v in rows)
        links = ""
        if info["dashboard_url"]:
            links += f'<p>Dashboard: <a href="{esc(info["dashboard_url"])}">{esc(info["dashboard_url"])}</a></p>'
        commands = info["commands"]
        if commands:
            links += (
                f'<p>SSH:</p><pre>{esc(commands["ssh"])}</pre>'
                f'<p>Pull every training run to your machine:</p><pre>{esc(commands["pull_runs"])}</pre>'
                f'<p>Push a dataset folder:</p><pre>{esc(commands["push_dataset"])}</pre>'
            )
        else:
            links += '<p class="muted">No public SSH port. Expose 22/tcp on the pod with a public IP to get SSH and rsync commands.</p>'
        if info["can_control"]:
            controls = (
                f'<form method="post" action="/pod/restart">{hidden}<button>Restart container</button></form>'
                '<p class="muted">Restarts this container: running training stops, /workspace is kept.</p>'
                f'<form method="post" action="/pod/stop">{hidden}<button class="danger">Stop pod</button></form>'
                '<p class="muted">Stops GPU billing. The container disk is reset; /workspace is kept for a later start.</p>'
            )
        else:
            controls = '<p class="muted">RUNPOD_API_KEY is not available, so the pod cannot be controlled from here.</p>'
        msg = f"<p>{message}</p>" if message else ""
        body = f"""{msg}
<fieldset><legend>Pod</legend><table>{table}</table></fieldset>
<fieldset><legend>Connect</legend>{links}</fieldset>
<fieldset><legend>Control</legend>{controls}</fieldset>"""
        self.send_html(self.page("Pod", body, session))

    def pod_action(self, action: str, session: str):
        try:
            status = pod.action(action)
        except (ValueError, RuntimeError) as exc:
            return self.pod_page(session, f'<span class="err">{esc(exc)}</span>')
        self.pod_page(session, f'<span class="ok">{esc(action)} requested: {esc(status)}.</span>')

    # ---------------------------------------------------------------- datasets

    def datasets_page(self, session: str, message: str):
        csrf = csrf_for(session)
        root = datasets.datasets_root()
        pending = sorted(UPLOAD_DIR.glob("*.zip")) if UPLOAD_DIR.is_dir() else []
        pending_rows = "".join(
            f'<tr><td class="name">{esc(p.name)}</td><td>{human_size(p.stat().st_size)}</td>'
            f'<td class="actions"><a href="/datasets/plan?path={quote(rel_of(p))}">import</a></td></tr>'
            for p in pending
        )
        pending_html = f"<table>{pending_rows}</table>" if pending_rows else '<p class="muted">None.</p>'

        existing = []
        if root.is_dir():
            existing = sorted(d for d in root.iterdir() if d.is_dir() and not d.name.startswith("."))
        inside = root == ROOT or root.is_relative_to(ROOT)
        existing_rows = "".join(
            f'<tr><td class="name">'
            + (f'<a href="/browse/{url_path(rel_of(d))}/">{esc(d.name)}</a>' if inside else esc(d.name))
            + f'</td><td class="actions"><a href="/datasets/export?name={quote(d.name)}">export</a></td></tr>'
            for d in existing
        )
        existing_html = f"<table>{existing_rows}</table>" if existing_rows else '<p class="muted">none</p>'

        with JOBS_LOCK:
            jobs = sorted((j for j in JOBS.values() if j["kind"] == "dataset"), key=lambda j: j["started"], reverse=True)
        msg = f"<p>{message}</p>" if message else ""
        body = f"""{msg}
<fieldset><legend>Upload a dataset zip</legend>
<form method="post" action="/datasets/upload" enctype="multipart/form-data">
<input type="hidden" name="csrf" value="{csrf}">
<label>Dataset name <input name="name" placeholder="defaults to the zip name"></label>
<label>Zip <input type="file" name="file" accept=".zip,application/zip" required></label>
<button>Upload and analyze</button></form>
<p class="muted">Nothing is written to the datasets folder until you confirm the preview. Any <code>.zip</code> already in the
workspace (rclone pull, runpodctl, scp) can be imported from the file browser with <em>import dataset</em>.</p>
</fieldset>
<fieldset><legend>Uploaded, not imported yet</legend>{pending_html}</fieldset>
<fieldset><legend>Imports and exports</legend>{self.jobs_table(jobs, "Job", "None yet.")}</fieldset>
<fieldset><legend>Datasets in {esc(root)}</legend>{existing_html}</fieldset>"""
        self.send_html(self.page("Datasets", body, session))

    def dataset_upload(self, session: str):
        match = re.search(r'boundary="?([^";]+)"?', self.headers.get("Content-Type", ""))
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if not match or length < 0:
            return self.send_error(400, "expected a multipart upload with Content-Length")
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        if length > shutil.disk_usage(UPLOAD_DIR).free:
            return self.send_error(507, "not enough disk space for this upload")

        token = secrets.token_hex(4)
        partial = UPLOAD_DIR / f".part-{token}"
        try:
            fields, filename = parse_multipart(self.rfile, length, match.group(1).encode(), partial)
        except ValueError as exc:
            partial.unlink(missing_ok=True)
            self.close_connection = True
            return self.send_error(400, str(exc))
        if not hmac.compare_digest(fields.get("csrf", ""), csrf_for(session)):
            partial.unlink(missing_ok=True)
            return self.send_error(403, "bad csrf token")
        if not filename or not filename.lower().endswith(".zip") or not partial.exists():
            partial.unlink(missing_ok=True)
            return self.datasets_page(session, '<span class="err">Choose a .zip file.</span>')

        stem = datasets.sanitize_stem(Path(filename.replace("\\", "/")).stem)
        final = UPLOAD_DIR / f"{token}-{stem}.zip"
        partial.rename(final)
        name = fields.get("name", "").strip() or stem
        self.redirect(f"/datasets/plan?path={quote(rel_of(final))}&name={quote(name)}")

    def dataset_options(self, params: dict[str, str]) -> dict:
        rel = params.get("path", "")
        default_name = Path(rel).stem
        if rel.startswith(UPLOAD_DIR.name + "/"):
            default_name = re.sub(r"^[0-9a-f]{8}-", "", default_name)
        return {
            "path": rel,
            "name": params.get("name", "").strip() or default_name,
            "mode": params.get("mode", "auto"),
            "swap": params.get("swap") == "1",
            "keep_unpaired": params.get("keep_unpaired") == "1",
            "merge": params.get("merge") == "1",
            "captions": params.get("captions", "auto"),
        }

    def options_error(self, options: dict) -> str | None:
        if options["mode"] not in ("auto", "standard", "edit"):
            return "mode must be auto, standard or edit"
        if options["captions"] not in ("auto", "plain", "edit"):
            return "captions must be auto, plain or edit"
        return None

    def dataset_source(self, rel: str) -> Path | None:
        source = resolve_rel(rel)
        if source is None or not source.is_file() or source.suffix.lower() != ".zip":
            return None
        return source

    def analyze_dataset(self, options: dict, source: Path, root: Path) -> datasets.Plan:
        return datasets.analyze(
            source,
            options["name"],
            mode=options["mode"],
            swap=options["swap"],
            keep_unpaired=options["keep_unpaired"],
            merge=options["merge"],
            captions=options["captions"],
            root=root,
        )

    def dataset_plan_page(self, session: str, params: dict[str, str], message: str = ""):
        options = self.dataset_options(params)
        error = self.options_error(options)
        if error:
            return self.send_error(400, error)
        source = self.dataset_source(options["path"])
        if source is None:
            return self.send_error(404, "zip not found in the workspace")
        root = datasets.datasets_root()
        plan = self.analyze_dataset(options, source, root)
        self.send_html(self.page("Import dataset", self.render_plan(session, options, source, root, plan, message), session))

    def render_plan(self, session: str, options: dict, source: Path, root: Path, plan: datasets.Plan, message: str) -> str:
        def checked(key):
            return " checked" if options[key] else ""

        def selected(value, key="mode"):
            return " selected" if options[key] == value else ""

        hidden = "".join(
            f'<input type="hidden" name="{k}" value="{esc(v)}">'
            for k, v in (
                ("path", options["path"]),
                ("name", options["name"]),
                ("mode", options["mode"]),
                ("swap", "1" if options["swap"] else ""),
                ("keep_unpaired", "1" if options["keep_unpaired"] else ""),
                ("merge", "1" if options["merge"] else ""),
                ("captions", options["captions"]),
            )
            if v
        )

        folder_rows = "".join(
            f'<tr><td class="name">{esc(root / folder)}</td><td>{len(entries)} file(s)</td>'
            f'<td class="muted">{"exists, merging" if (root / folder).exists() else "new"}</td></tr>'
            for folder, entries in plan.folders.items()
        )
        sample_rows = "".join(
            f'<tr><td>{esc(s["stem"])}</td><td class="name">{esc(s["target"])}</td>'
            f'<td class="name">{"<br>".join(esc(c) for c in s["controls"]) or "-"}</td>'
            f'<td class="name muted">{esc(s["caption"]) or "-"}</td></tr>'
            for s in plan.samples
        )
        notes = "".join(f"<li>{esc(n)}</li>" for n in plan.notes)
        errors = "".join(f'<li class="err">{esc(e)}</li>' for e in plan.errors)

        usage = ""
        caption_hint = ""
        if not plan.errors and plan.alt_caption_variant:
            caption_hint = (
                f" Caption Extension <code>txt</code> trains on the {esc(plan.caption_variant)} captions, "
                f"<code>{esc(plan.alt_caption_variant)}.txt</code> on the {esc(plan.alt_caption_variant)} ones."
            )
        if not plan.errors and plan.mode == "edit":
            controls = ", ".join(plan.control_folders)
            usage = (
                f"<p>In the job: <strong>Target Dataset</strong> = <code>{esc(plan.name)}</code>, "
                f"<strong>Control Dataset{'s 1-' + str(len(plan.control_folders)) if len(plan.control_folders) > 1 else ''}</strong> = "
                f"<code>{esc(controls)}</code>"
                + (f", mask_path = <code>{esc(root / plan.mask_folder)}</code> (YAML)" if plan.mask_folder else "")
                + f".{caption_hint}</p>"
            )
        elif not plan.errors:
            usage = f"<p>In the job: <strong>Target Dataset</strong> = <code>{esc(plan.name)}</code>.{caption_hint}</p>"

        disabled = " disabled" if plan.errors else ""
        msg = f"<p>{message}</p>" if message else ""
        return f"""{msg}<p><a href="/datasets">&larr; Datasets</a></p>
<h3>Import {esc(source.name)}</h3>
<fieldset><legend>Options</legend>
<form method="get" action="/datasets/plan">
<input type="hidden" name="path" value="{esc(options["path"])}">
<label>Dataset name <input name="name" value="{esc(options["name"])}"></label>
<label>Type <select name="mode">
<option value="auto"{selected("auto")}>auto-detect</option>
<option value="standard"{selected("standard")}>standard (images/videos/audio + captions)</option>
<option value="edit"{selected("edit")}>edit (target + control images)</option></select></label>
<label><code>&lt;stem&gt;.txt</code> caption <select name="captions">
<option value="auto"{selected("auto", "captions")}>auto (edit captions for edit datasets, plain otherwise)</option>
<option value="plain"{selected("plain", "captions")}>plain (&lt;stem&gt;.txt)</option>
<option value="edit"{selected("edit", "captions")}>edit (&lt;stem&gt;_edit.txt, instructions)</option></select></label>
<label><input type="checkbox" name="swap" value="1"{checked("swap")}> swap target and control</label>
<label><input type="checkbox" name="keep_unpaired" value="1"{checked("keep_unpaired")}> keep targets that have no control</label>
<label><input type="checkbox" name="merge" value="1"{checked("merge")}> merge into existing dataset folders</label>
<button>Re-analyze</button></form></fieldset>

<fieldset><legend>Plan</legend>
<p>Type: <strong>{esc(plan.mode)}</strong> &middot; detected from: {esc(plan.layout)} &middot; {human_size(plan.total_bytes)} to extract</p>
{f'<ul>{errors}</ul>' if errors else ''}
<table><tr><th>Destination</th><th>Contents</th><th></th></tr>{folder_rows}</table>
<ul>{notes}</ul>
{usage}
<form method="post" action="/datasets/import">
<input type="hidden" name="csrf" value="{csrf_for(session)}">{hidden}
<button{disabled}>Import</button></form>
</fieldset>

<fieldset><legend>Sample items</legend>
<table><tr><th>Name</th><th>Target</th><th>Control</th><th>Caption</th></tr>{sample_rows}</table>
</fieldset>"""

    def dataset_import(self, form: dict[str, str], session: str):
        options = self.dataset_options(form)
        error = self.options_error(options)
        if error:
            return self.send_error(400, error)
        source = self.dataset_source(options["path"])
        if source is None:
            return self.send_error(404, "zip not found in the workspace")
        root = datasets.datasets_root()
        plan = self.analyze_dataset(options, source, root)
        if plan.errors:
            body = self.render_plan(session, options, source, root, plan, '<span class="err">Fix the errors below first.</span>')
            return self.send_html(self.page("Import dataset", body, session), 409)

        def work(ctx):
            ctx.log(f"importing {source.name} as {plan.mode} dataset '{plan.name}' into {root}")
            for note in plan.notes:
                ctx.log(f"  {note}")
            datasets.execute(plan, root, ctx.log, ctx.cancelled)
            if source.parent == UPLOAD_DIR:
                source.unlink(missing_ok=True)
                ctx.log(f"removed uploaded {source.name}")
            ctx.log("done")

        job_id = start_job("dataset", f"import {source.name} -> {plan.name} ({plan.mode})", work)
        self.redirect(f"/jobs/{job_id}")

    # ---------------------------------------------------------------- dataset export

    def export_options(self, params: dict[str, list[str]], root: Path) -> dict:
        name = params.get("name", [""])[0]
        if params.get("configured", [""])[0] == "1":
            controls = [c for c in params.get("control", []) if c]
            mask = params.get("mask", [""])[0] or None
        else:
            controls, mask = dataset_export.companions(root, name)
        return {"name": name, "controls": controls, "mask": mask}

    def export_query(self, options: dict) -> str:
        parts = [("name", options["name"]), ("configured", "1")]
        parts += [("control", c) for c in options["controls"]]
        if options["mask"]:
            parts.append(("mask", options["mask"]))
        return "&".join(f"{k}={quote(v)}" for k, v in parts)

    def dataset_export_page(self, session: str, params: dict[str, list[str]], message: str = ""):
        root = datasets.datasets_root()
        options = self.export_options(params, root)
        names = dataset_export.list_datasets(root)
        if options["name"] not in names:
            return self.send_error(404, "dataset not found")
        plan = dataset_export.plan_export(root, options["name"], options["controls"], options["mask"])
        csrf = csrf_for(session)
        companion_controls, companion_mask = dataset_export.companions(root, options["name"])
        others = [n for n in names if n != options["name"]]
        ordered = options["controls"] + [n for n in companion_controls if n not in options["controls"]]
        ordered += [n for n in others if n not in ordered]
        control_boxes = "".join(
            f'<label><input type="checkbox" name="control" value="{esc(n)}"'
            f'{" checked" if n in options["controls"] else ""}> {esc(n)}</label>'
            for n in ordered
        ) or '<p class="muted">No other dataset folders.</p>'
        mask_options = '<option value="">none</option>' + "".join(
            f'<option value="{esc(n)}"{" selected" if n == options["mask"] else ""}>{esc(n)}</option>' for n in others
        )
        hidden = f'<input type="hidden" name="name" value="{esc(options["name"])}"><input type="hidden" name="configured" value="1">'
        hidden += "".join(f'<input type="hidden" name="control" value="{esc(c)}">' for c in options["controls"])
        if options["mask"]:
            hidden += f'<input type="hidden" name="mask" value="{esc(options["mask"])}">'

        remotes = list_remotes()
        remote_options = "".join(f'<option value="{esc(r)}">{esc(r)}</option>' for r in remotes)
        remote_html = (
            f'<label><input type="radio" name="dest" value="remote"> cloud remote '
            f'<select name="remote">{remote_options}</select></label>'
            f'<label>Remote folder <input name="remote_path" size="50" value="ai-toolkit/datasets"></label>'
            if remotes
            else '<p class="muted">No rclone remotes configured. Add Google Drive, Dropbox, S3 or SFTP on <a href="/remotes">Remotes</a> to export there.</p>'
        )
        notes = "".join(f"<li>{esc(n)}</li>" for n in plan.notes)
        errors = "".join(f'<li class="err">{esc(e)}</li>' for e in plan.errors)
        disabled = " disabled" if plan.errors else ""
        download = (
            f'<a href="/datasets/export.zip?{self.export_query(options)}">Download zip</a>' if not plan.errors else ""
        )
        msg = f"<p>{message}</p>" if message else ""
        body = f"""{msg}<p><a href="/datasets">&larr; Datasets</a></p>
<h3>Export {esc(options["name"])}</h3>
<fieldset><legend>Folders</legend>
<form method="get" action="/datasets/export">
<input type="hidden" name="name" value="{esc(options["name"])}"><input type="hidden" name="configured" value="1">
<p>Control folders, in slot order (auto-selected: {esc(", ".join(companion_controls) or "none")}):</p>
{control_boxes}
<label>Mask folder <select name="mask">{mask_options}</select></label>
<p class="muted">Auto-selected mask: {esc(companion_mask or "none")}</p>
<button>Re-check</button></form></fieldset>

<fieldset><legend>Zip contents</legend>
{f'<ul>{errors}</ul>' if errors else ''}
<p>{len(plan.entries)} file(s), {human_size(plan.total_bytes)}, flat layout: targets + <code>&lt;stem&gt;.txt</code> + <code>&lt;stem&gt;_edit.txt</code>{" + shared reference" if plan.shared else ""}.</p>
<ul>{notes}</ul>
<p class="actions">{download}</p>
<form method="post" action="/datasets/export">
<input type="hidden" name="csrf" value="{csrf}">{hidden}
<label><input type="radio" name="dest" value="workspace" checked> save to <code>{esc(ROOT / "exports")}</code></label>
{remote_html}
<button{disabled}>Export</button></form>
</fieldset>"""
        self.send_html(self.page(f"Export {options['name']}", body, session))

    def dataset_export_download(self, params: dict[str, list[str]]):
        root = datasets.datasets_root()
        options = self.export_options(params, root)
        plan = dataset_export.plan_export(root, options["name"], options["controls"], options["mask"])
        if plan.errors:
            return self.send_error(400, "; ".join(plan.errors))
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(options['name'])}.zip")
        self.send_header("Connection", "close")
        self.security_headers()
        self.end_headers()
        self.close_connection = True
        dataset_export.write_zip(plan, StreamWriter(self.wfile))

    def dataset_export_start(self, form: dict[str, str], session: str):
        root = datasets.datasets_root()
        options = self.export_options(self.form_lists, root)
        query = {k: v for k, v in self.form_lists.items() if k in ("name", "configured", "control", "mask")}
        plan = dataset_export.plan_export(root, options["name"], options["controls"], options["mask"])
        if plan.errors:
            return self.dataset_export_page(session, query, '<span class="err">Fix the errors below first.</span>')
        dest = form.get("dest", "")
        name = options["name"]

        if dest == "workspace":
            out_dir = ROOT / "exports"
            out_dir.mkdir(parents=True, exist_ok=True)
            if plan.total_bytes > shutil.disk_usage(out_dir).free:
                return self.dataset_export_page(session, query, '<span class="err">Not enough disk space for the zip.</span>')

            def work(ctx):
                out = out_dir / f"{name}.zip"
                if out.exists():
                    out = out_dir / f"{name}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"
                partial = out.with_name(f".{out.name}.part")
                try:
                    dataset_export.write_zip(plan, partial, ctx.cancelled, ctx.log)
                    partial.rename(out)
                finally:
                    partial.unlink(missing_ok=True)
                ctx.log(f"saved {out}")

            job_id = start_job("dataset", f"export {name} -> {ROOT / 'exports'}", work)
            return self.redirect(f"/jobs/{job_id}")

        if dest == "remote":
            remote = form.get("remote", "").strip().rstrip(":")
            remote_path = form.get("remote_path", "").strip().strip("/")
            if not REMOTE_NAME_RE.match(remote) or remote not in list_remotes():
                return self.dataset_export_page(session, query, '<span class="err">Choose a configured remote.</span>')
            tmp_dir = ROOT / ".exports"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            if plan.total_bytes > shutil.disk_usage(tmp_dir).free:
                return self.dataset_export_page(session, query, '<span class="err">Not enough disk space to stage the zip.</span>')
            target = f"{remote}:{remote_path + '/' if remote_path else ''}{name}.zip"

            def work(ctx):
                ctx.log(f"checking {remote}:")
                error = check_remote(remote)
                if error:
                    raise RuntimeError(f"{remote} is not reachable: {error}")
                tmp = tmp_dir / f"{secrets.token_hex(4)}-{name}.zip"
                try:
                    dataset_export.write_zip(plan, tmp, ctx.cancelled, ctx.log)
                    ctx.run(["rclone", "copyto", str(tmp), target, "--stats", "10s", "--stats-one-line", "--stats-log-level", "NOTICE"])
                finally:
                    tmp.unlink(missing_ok=True)
                ctx.log(f"uploaded {target}")

            job_id = start_job("dataset", f"export {name} -> {target}", work)
            return self.redirect(f"/jobs/{job_id}")

        self.dataset_export_page(session, query, '<span class="err">Choose a destination.</span>')


def main():
    ROOT.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    bar = "=" * 64
    lines = [bar, f" Workspace Hub on {HOST}:{PORT}{BASE_PATH or ''}, serving {ROOT}"]
    if PASSWORD_GENERATED:
        lines.append(f" Password (dashboard, AI Toolkit, hub): {PASSWORD}")
        lines.append(" (generated for this container; set ACCESS_PASSWORD to choose one)")
    else:
        lines.append(" Password: from ACCESS_PASSWORD")
    dashboard = pod.proxy_url(pod.DASHBOARD_PORT)
    if dashboard:
        lines.append(f" Dashboard: {dashboard}")
    ssh = pod.ssh_target()
    if ssh:
        lines.append(f" SSH: ssh root@{ssh[0]} -p {ssh[1]}")
    lines.append(bar)
    print("\n".join(lines), flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
