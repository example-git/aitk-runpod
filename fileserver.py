#!/usr/bin/env python3
"""Password-protected workspace file browser with streaming zip downloads, dataset import and rclone transfers.

Environment:
  FILES_PASSWORD            login password (start.sh generates one when unset)
  FILES_PASSWORD_GENERATED  "1" when the password was generated, so it is printed to the log
  FILES_ROOT                directory to expose (default /workspace)
  FILES_PORT                listen port (default 8686)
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

ROOT = Path(os.environ.get("FILES_ROOT", "/workspace")).resolve()
PORT = int(os.environ.get("FILES_PORT", "8686"))
PASSWORD = os.environ.get("FILES_PASSWORD") or secrets.token_urlsafe(18)
PASSWORD_GENERATED = os.environ.get("FILES_PASSWORD_GENERATED") == "1" or not os.environ.get("FILES_PASSWORD")
RCLONE_CONF = Path(os.environ.get("RCLONE_CONFIG", str(Path.home() / ".config/rclone/rclone.conf")))
JOB_LOG_DIR = Path("/tmp/fileserver-jobs")
UPLOAD_DIR = ROOT / ".uploads"

SESSION_TTL = 7 * 24 * 3600
CHUNK = 1024 * 1024
MAX_FORM_BYTES = 1024 * 1024
CSRF_KEY = secrets.token_bytes(32)
REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]*$")
REMOTE_TYPES = ["drive", "dropbox", "onedrive", "s3", "b2"]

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
    server_version = "workspace-files"
    sys_version = ""

    def log_message(self, fmt, *args):
        sys.stdout.write(f"[files] {self.address_string()} {fmt % args}\n")

    # ---------------------------------------------------------------- helpers

    def session(self) -> str | None:
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            return None
        morsel = cookie.get("files_session")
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
        return self.headers.get("X-Forwarded-Proto", "").lower() == "https"

    def security_headers(self):
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")

    def send_html(self, body: str, status: int = 200, extra_headers: dict | None = None):
        data = body.encode()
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
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def page(self, title: str, body: str, session: str | None, refresh: int | None = None) -> str:
        nav = ""
        if session:
            nav = (
                '<a href="/browse/">Files</a><a href="/datasets">Datasets</a><a href="/sync">Cloud sync</a>'
                f'<form method="post" action="/logout"><input type="hidden" name="csrf" value="{csrf_for(session)}">'
                '<button>Log out</button></form>'
            )
        meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
        return (
            '<!doctype html><html><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"{meta}<title>{esc(title)}</title><style>{CSS}</style></head>"
            f"<body><header><strong>workspace</strong>{nav}</header><main>{body}</main></body></html>"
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
            return self.send_html(self.login_page(""))
        session = self.session()
        if not session:
            return self.redirect("/login")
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
            return self.redirect("/login", {"Set-Cookie": "files_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"})
        if path == "/sync/run":
            return self.start_transfer(form, session)
        if path == "/sync/remote":
            return self.add_remote(form, session)
        if path == "/sync/config":
            return self.replace_config(form, session)
        if path.startswith("/jobs/stop/"):
            return self.stop_job(path[len("/jobs/stop/"):])
        if path == "/datasets/import":
            return self.dataset_import(form, session)
        if path == "/datasets/export":
            return self.dataset_export_start(form, session)
        if path == "/sync/test":
            return self.test_remote(form, session)
        self.send_error(404)

    # ---------------------------------------------------------------- auth

    def login_page(self, error: str) -> str:
        err = f'<p class="err">{esc(error)}</p>' if error else ""
        body = (
            f"<h2>Log in</h2>{err}"
            '<form method="post" action="/login">'
            '<label>Password <input type="password" name="password" autofocus required></label>'
            "<button>Log in</button></form>"
        )
        return self.page("Log in", body, None)

    def login(self, form: dict[str, str]):
        if not hmac.compare_digest(form.get("password", "").encode(), PASSWORD.encode()):
            time.sleep(1)
            return self.send_html(self.login_page("Wrong password"), 401)
        token = secrets.token_urlsafe(32)
        now = time.time()
        with SESSIONS_LOCK:
            for key in [k for k, exp in SESSIONS.items() if exp < now]:
                del SESSIONS[key]
            SESSIONS[token] = now + SESSION_TTL
        cookie = f"files_session={token}; Path=/; Max-Age={SESSION_TTL}; HttpOnly; SameSite=Strict"
        if self.secure_cookie():
            cookie += "; Secure"
        self.redirect("/browse/", {"Set-Cookie": cookie})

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
                        sys.stdout.write(f"[files] zip skipped {file_path}: {exc}\n")

    # ---------------------------------------------------------------- rclone

    def sync_page(self, session: str, local_path: str, message: str):
        csrf = csrf_for(session)
        remotes = list_remotes()
        remote_list = ", ".join(esc(r) for r in remotes) or '<span class="muted">none configured</span>'
        test_options = "".join(f'<option value="{esc(r)}">{esc(r)}</option>' for r in remotes)
        options = "".join(f'<option value="{esc(r)}">' for r in remotes)
        type_options = "".join(f'<option value="{t}">{t}</option>' for t in REMOTE_TYPES)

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
<p>Configured: {remote_list}</p>
<form method="post" action="/sync/test">
<input type="hidden" name="csrf" value="{csrf}">
<label>Test a remote <select name="remote">{test_options}</select></label>
<button{" disabled" if not remotes else ""}>Test</button></form>
<p class="muted">On a machine with a browser run <code>rclone authorize "drive"</code> (or <code>"dropbox"</code>) and paste the JSON token it prints.
Config lives in the container only and is gone when the container is removed.</p>
<form method="post" action="/sync/remote">
<input type="hidden" name="csrf" value="{csrf}">
<label>Name <input name="name" required placeholder="gdrive"></label>
<label>Type <select name="type">{type_options}</select></label>
<label>Token JSON <textarea name="token" rows="3" cols="70" required></textarea></label>
<button>Add remote</button></form>
<details><summary>Paste a whole rclone.conf instead</summary>
<form method="post" action="/sync/config">
<input type="hidden" name="csrf" value="{csrf}">
<textarea name="config" rows="10" cols="80" required></textarea><br>
<button class="danger">Replace rclone.conf</button></form></details>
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

    def add_remote(self, form: dict[str, str], session: str):
        name = form.get("name", "").strip()
        remote_type = form.get("type", "")
        if not REMOTE_NAME_RE.match(name) or remote_type not in REMOTE_TYPES:
            return self.sync_page(session, "", '<span class="err">Invalid remote name or type.</span>')
        try:
            token = json.dumps(json.loads(form.get("token", "")), separators=(",", ":"))
        except json.JSONDecodeError:
            return self.sync_page(session, "", '<span class="err">Token is not valid JSON.</span>')

        config = configparser.ConfigParser(interpolation=None)
        config.optionxform = str
        if RCLONE_CONF.exists():
            config.read(RCLONE_CONF)
        config[name] = {"type": remote_type, "token": token}
        if remote_type == "drive":
            config[name]["scope"] = "drive"
        RCLONE_CONF.parent.mkdir(parents=True, exist_ok=True)
        with open(RCLONE_CONF, "w") as handle:
            config.write(handle)
        RCLONE_CONF.chmod(0o600)
        self.sync_page(session, "", f'<span class="ok">Remote {esc(name)} saved.</span>')

    def replace_config(self, form: dict[str, str], session: str):
        RCLONE_CONF.parent.mkdir(parents=True, exist_ok=True)
        RCLONE_CONF.write_text(form.get("config", "").replace("\r\n", "\n"))
        RCLONE_CONF.chmod(0o600)
        self.sync_page(session, "", '<span class="ok">rclone.conf replaced.</span>')

    def test_remote(self, form: dict[str, str], session: str):
        remote = form.get("remote", "").strip().rstrip(":")
        if not REMOTE_NAME_RE.match(remote):
            return self.sync_page(session, "", '<span class="err">Invalid remote name.</span>')
        error = check_remote(remote)
        if error:
            return self.sync_page(session, "", f'<span class="err">{esc(remote)}: {esc(error)}</span>')
        self.sync_page(session, "", f'<span class="ok">{esc(remote)} is reachable.</span>')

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
            else '<p class="muted">No rclone remotes configured. Add Google Drive or Dropbox on <a href="/sync">Cloud sync</a> to export there.</p>'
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
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    bar = "=" * 64
    lines = [bar, f" Workspace file server on port {PORT}, serving {ROOT}"]
    if PASSWORD_GENERATED:
        lines.append(f" Password: {PASSWORD}")
        lines.append(" (generated for this container; set FILES_PASSWORD to choose one)")
    else:
        lines.append(" Password: from FILES_PASSWORD")
    lines.append(bar)
    print("\n".join(lines), flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
