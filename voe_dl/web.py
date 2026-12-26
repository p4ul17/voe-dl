import argparse
import base64
import binascii
import collections
import hmac
import http.server
import io
import json
import os
import re
import signal
import socketserver
import sys
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

from voe_dl import piping

piping.disable_piping()

from voe_dl import downloader  # noqa: E402
from voe_dl.http_client import session  # noqa: E402
from voe_dl.naming import extract_episode_tag, generate_custom_filename  # noqa: E402

# Make sure downloads work even when the server's stdout is not a TTY
# (for example inside Docker). Piping is only for the command line tool.
downloader.PIPED = False

MAX_LOG_LINES = 400
MAX_BODY_BYTES = 256 * 1024
FINISHED_STATUSES = ("done", "failed", "canceled")
_TRUTHY = ("1", "true", "yes", "on")
_PROGRESS_LINE_RE = re.compile(r"^\[download\]\s+[\d.]+%")
_INVALID_NAME_RE = re.compile(r'[\\/*?:"<>|]')
_INDEX_HTML = None


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class ConflictError(ValueError):
    pass


class Config(object):
    def __init__(self, output_dir, data_dir, host="0.0.0.0", port=8080, max_concurrent=1,
                 proxy=None, auth_user="", auth_password="", verbose=False, temp_dir=None):
        self.host = host
        self.port = int(port)
        self.output_dir = str(Path(output_dir).expanduser().resolve())
        self.data_dir = str(Path(data_dir).expanduser().resolve())
        if temp_dir:
            self.temp_dir = str(Path(temp_dir).expanduser().resolve())
        else:
            self.temp_dir = os.path.join(self.data_dir, "tmp")
        self.max_concurrent = max(1, int(max_concurrent))
        self.proxy = proxy or None
        self.auth_user = (auth_user or "").strip()
        self.auth_password = auth_password or ""
        if self.auth_password and not self.auth_user:
            self.auth_user = "admin"
        if not self.auth_password:
            self.auth_user = ""
        self.verbose = bool(verbose)


class Job(object):
    def __init__(self, job_id, url, name=None, created_at=None):
        self.id = int(job_id)
        self.url = url
        self.name = name or None
        self.status = "queued"
        self.progress = None
        self.filename = None
        self.error = None
        self.created_at = created_at or _now_iso()
        self.started_at = None
        self.finished_at = None
        self._event = threading.Event()
        self._log = collections.deque(maxlen=MAX_LOG_LINES)
        self._partial = ""
        self._log_lock = threading.Lock()

    def reset(self):
        self.progress = None
        self.filename = None
        self.error = None
        self.started_at = None
        self.finished_at = None
        self._event.clear()

    def clear_log(self):
        with self._log_lock:
            self._log.clear()
            self._partial = ""

    def append_output(self, text):
        if not text:
            return
        with self._log_lock:
            self._partial += text
            parts = re.split(r"\r\n|\r|\n", self._partial)
            self._partial = parts.pop()
            for line in parts:
                line = line.rstrip()
                if line and not _PROGRESS_LINE_RE.match(line):
                    self._log.append(line)

    def get_log(self):
        with self._log_lock:
            lines = list(self._log)
            tail = self._partial.strip()
            if tail and not _PROGRESS_LINE_RE.match(tail):
                lines.append(tail)
            return "\n".join(lines)

    def last_error(self):
        with self._log_lock:
            for line in reversed(self._log):
                if line.startswith("[!]"):
                    return line
            tail = self._partial.strip()
            if tail.startswith("[!]"):
                return tail
        return None

    def to_dict(self):
        progress = dict(self.progress) if isinstance(self.progress, dict) else self.progress
        return {
            "id": self.id,
            "url": self.url,
            "name": self.name,
            "status": self.status,
            "progress": progress,
            "filename": self.filename,
            "error": self.error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }

    @classmethod
    def from_record(cls, record):
        job = cls(record["id"], record["url"], record.get("name"), record.get("created_at"))
        status = record.get("status", "queued")
        if status in FINISHED_STATUSES or status == "queued":
            job.status = status
        else:
            # Interrupted downloads and any unknown state go back to the queue.
            job.status = "queued"
        if job.status != "queued":
            job.progress = record.get("progress")
            job.filename = record.get("filename")
            job.error = record.get("error")
            job.started_at = record.get("started_at")
            job.finished_at = record.get("finished_at")
        return job


def sanitize_custom_name(name):
    if not name:
        return None
    name = _INVALID_NAME_RE.sub("_", str(name)).strip()
    if name.lower().endswith(".mp4"):
        name = name[:-4]
    name = name.strip(" .")
    return name or None


def parse_url_lines(text):
    urls = []
    title = None
    for raw in str(text).splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#:"):
            if title is None:
                title = line[2:].strip() or None
            continue
        if line.startswith("#"):
            continue
        urls.append(line)
    return urls, title


def validate_url(url):
    if any(ch.isspace() for ch in url):
        return False
    parts = urlsplit(url)
    return parts.scheme.lower() in ("http", "https") and bool(parts.netloc)


class _JobContext(threading.local):
    job = None


_job_context = _JobContext()


class _RoutingStream(io.TextIOBase):
    """Send output written by download worker threads to that job's log."""

    def __init__(self, fallback):
        self._fallback = fallback

    def write(self, text):
        if not text:
            return 0
        job = getattr(_job_context, "job", None)
        if job is not None:
            job.append_output(text)
            return len(text)
        return self._fallback.write(text)

    def flush(self):
        if getattr(_job_context, "job", None) is None:
            self._fallback.flush()

    def writable(self):
        return True

    def isatty(self):
        return False

    @property
    def encoding(self):
        return getattr(self._fallback, "encoding", "utf-8") or "utf-8"

    def fileno(self):
        if getattr(_job_context, "job", None) is not None:
            raise io.UnsupportedOperation("fileno")
        return self._fallback.fileno()


class QueueManager(object):
    def __init__(self, config):
        self.config = config
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._jobs = collections.OrderedDict()
        self._next_id = 1
        self._shutdown = False
        self._started = False
        self._workers = []
        self._stream_lock = threading.Lock()
        self._orig_stdout = None
        self._orig_stderr = None
        self._queue_path = os.path.join(self.config.data_dir, "queue.json")
        os.makedirs(self.config.output_dir, exist_ok=True)
        os.makedirs(self.config.data_dir, exist_ok=True)
        os.makedirs(self.config.temp_dir, exist_ok=True)
        self._load()

    # -- lifecycle ---------------------------------------------------------

    def start(self):
        with self._cond:
            if self._started:
                return
            self._started = True
            self._shutdown = False
            self._install_streams()
            for index in range(self.config.max_concurrent):
                worker = threading.Thread(
                    target=self._worker_loop,
                    name="voe-dl-worker-%d" % (index + 1),
                    daemon=True,
                )
                worker.start()
                self._workers.append(worker)

    def stop(self, timeout=5):
        with self._cond:
            if not self._started:
                return
            self._shutdown = True
            for job in self._jobs.values():
                if job.status == "downloading":
                    job._event.set()
            self._cond.notify_all()
            workers = list(self._workers)
            self._workers = []
        deadline = time.time() + timeout
        for worker in workers:
            worker.join(max(0.0, deadline - time.time()))
        with self._cond:
            self._started = False
            self._persist_locked()
        self._restore_streams()

    def _install_streams(self):
        with self._stream_lock:
            self._orig_stdout = sys.stdout
            self._orig_stderr = sys.stderr
            sys.stdout = _RoutingStream(sys.stdout)
            sys.stderr = _RoutingStream(sys.stderr)

    def _restore_streams(self):
        with self._stream_lock:
            if isinstance(sys.stdout, _RoutingStream):
                sys.stdout = self._orig_stdout
            if isinstance(sys.stderr, _RoutingStream):
                sys.stderr = self._orig_stderr
            self._orig_stdout = None
            self._orig_stderr = None

    # -- public API --------------------------------------------------------

    def add_jobs(self, text, name=None):
        urls, title = parse_url_lines(text)
        if not urls:
            raise ValueError("No URLs were provided.")
        invalid = [url for url in urls if not validate_url(url)]
        if invalid:
            raise ValueError("Invalid URL(s): " + ", ".join(invalid[:3]))
        base_name = sanitize_custom_name(name) or sanitize_custom_name(title)
        created = []
        with self._cond:
            for index, url in enumerate(urls, 1):
                job_name = None
                if base_name:
                    if len(urls) > 1:
                        episode = extract_episode_tag(url, index)
                        job_name = generate_custom_filename(base_name, episode, ext="")
                    else:
                        job_name = base_name
                job = Job(self._next_id, url, job_name)
                self._next_id += 1
                self._jobs[job.id] = job
                created.append(job)
            self._persist_locked()
            self._cond.notify_all()
            return [self._snapshot_locked(job) for job in created]

    def list_jobs(self):
        with self._lock:
            return {
                "jobs": [self._snapshot_locked(job) for job in self._jobs.values()],
                "stats": self._stats_locked(),
                "settings": {
                    "max_concurrent": self.config.max_concurrent,
                    "output_dir": self.config.output_dir,
                    "temp_dir": self.config.temp_dir,
                },
            }

    def stats(self):
        with self._lock:
            return self._stats_locked()

    def get_log(self, job_id):
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            return {"id": job.id, "status": job.status, "log": job.get_log()}

    def cancel_job(self, job_id):
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job.status == "queued":
                job.status = "canceled"
                job.finished_at = _now_iso()
                self._persist_locked()
                self._cond.notify_all()
            elif job.status == "downloading":
                job._event.set()
            else:
                raise ConflictError("Job is already finished")
            return self._snapshot_locked(job)

    def retry_job(self, job_id):
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job.status not in ("failed", "canceled"):
                raise ConflictError("Only failed or canceled jobs can be retried")
            job.reset()
            job.clear_log()
            job.status = "queued"
            self._persist_locked()
            self._cond.notify_all()
            return self._snapshot_locked(job)

    def remove_job(self, job_id):
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None:
                return False
            if job.status == "downloading":
                raise ConflictError("Cancel the download before removing it")
            del self._jobs[job_id]
            self._persist_locked()
            return True

    def clear_finished(self):
        with self._cond:
            finished = [job_id for job_id, job in self._jobs.items() if job.status in FINISHED_STATUSES]
            for job_id in finished:
                del self._jobs[job_id]
            if finished:
                self._persist_locked()
            return len(finished)

    # -- worker ------------------------------------------------------------

    def _next_queued_locked(self):
        for job in self._jobs.values():
            if job.status == "queued":
                return job
        return None

    def _worker_loop(self):
        while True:
            with self._cond:
                if self._shutdown:
                    return
                job = self._next_queued_locked()
                while job is None and not self._shutdown:
                    self._cond.wait(0.5)
                    if self._shutdown:
                        return
                    job = self._next_queued_locked()
                if self._shutdown:
                    return
                job.reset()
                job.status = "downloading"
                job.started_at = _now_iso()
                self._persist_locked()
            self._execute(job)

    def _execute(self, job):
        args = SimpleNamespace(
            output_dir=self.config.output_dir,
            temp_dir=self.config.temp_dir,
            name=job.name,
            dry_run=False,
            proxy=self.config.proxy,
            progress_callback=lambda data: self._on_progress(job, data),
        )
        _job_context.job = job
        ok = False
        try:
            ok = bool(downloader.download(job.url, args, job._event))
        except Exception as exc:
            job.append_output("[!] Unexpected error: %s" % exc)
            ok = False
        finally:
            _job_context.job = None
        with self._cond:
            interrupted = job._event.is_set() and self._shutdown
            canceled = job._event.is_set() and not self._shutdown
            if interrupted:
                job.reset()
                job.status = "queued"
            elif canceled:
                job.status = "canceled"
                job.finished_at = _now_iso()
            elif ok:
                job.status = "done"
                job.finished_at = _now_iso()
                job.error = None
                if job.progress is None:
                    job.progress = {
                        "percent": 100.0,
                        "downloaded_bytes": None,
                        "total_bytes": None,
                        "speed": None,
                        "eta": 0,
                        "fragment_index": None,
                        "fragment_count": None,
                    }
            else:
                job.status = "failed"
                job.finished_at = _now_iso()
                job.error = job.last_error() or "Download failed"
            self._persist_locked()
            self._cond.notify_all()

    def _on_progress(self, job, data):
        status = data.get("status")
        filename = data.get("filename")
        base = os.path.basename(str(filename)) if filename else None
        if base and base.endswith(".part"):
            base = base[:-5]
        with self._lock:
            if status == "downloading":
                total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
                downloaded = data.get("downloaded_bytes") or 0
                fragment_index = data.get("fragment_index")
                fragment_count = data.get("fragment_count")
                percent = None
                if total:
                    percent = round(min(100.0, downloaded * 100.0 / total), 1)
                elif fragment_index is not None and fragment_count:
                    percent = round(min(100.0, fragment_index * 100.0 / fragment_count), 1)
                job.progress = {
                    "percent": percent,
                    "downloaded_bytes": downloaded or None,
                    "total_bytes": total or None,
                    "speed": data.get("speed"),
                    "eta": data.get("eta"),
                    "fragment_index": fragment_index,
                    "fragment_count": fragment_count,
                }
                if base:
                    job.filename = base
            elif status == "finished":
                previous = job.progress or {}
                total = data.get("total_bytes") or previous.get("total_bytes")
                downloaded = data.get("downloaded_bytes") or total
                job.progress = {
                    "percent": 100.0,
                    "downloaded_bytes": downloaded,
                    "total_bytes": total,
                    "speed": None,
                    "eta": 0,
                    "fragment_index": None,
                    "fragment_count": None,
                }
                if base:
                    job.filename = base

    # -- persistence -------------------------------------------------------

    def _snapshot_locked(self, job):
        return job.to_dict()

    def _stats_locked(self):
        counts = {"queued": 0, "downloading": 0, "done": 0, "failed": 0, "canceled": 0}
        for job in self._jobs.values():
            counts[job.status] = counts.get(job.status, 0) + 1
        return counts

    def _load(self):
        if not os.path.isfile(self._queue_path):
            return
        try:
            with open(self._queue_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError) as exc:
            print("[voe-dl-web] Could not read queue file %s: %s" % (self._queue_path, exc), file=sys.__stderr__ or sys.stderr)
            return
        records = payload.get("jobs", []) if isinstance(payload, dict) else []
        loaded = []
        for record in records:
            if not isinstance(record, dict):
                continue
            try:
                job = Job.from_record(record)
            except (KeyError, TypeError, ValueError):
                continue
            if job.id <= 0 or not isinstance(job.url, str):
                continue
            loaded.append(job)
        loaded.sort(key=lambda job: job.id)
        for job in loaded:
            if job.id in self._jobs:
                continue
            self._jobs[job.id] = job
        if loaded:
            self._next_id = max(job.id for job in self._jobs.values()) + 1

    def _persist_locked(self):
        temp_path = self._queue_path + ".tmp"
        payload = {"version": 1, "jobs": [job.to_dict() for job in self._jobs.values()]}
        try:
            with open(temp_path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self._queue_path)
        except OSError as exc:
            print("[voe-dl-web] Could not save queue file %s: %s" % (self._queue_path, exc), file=sys.__stderr__ or sys.stderr)


class WebServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, handler_class, manager):
        self.manager = manager
        self.config = manager.config
        self.verbose = manager.config.verbose
        http.server.HTTPServer.__init__(self, server_address, handler_class)


def _index_html():
    global _INDEX_HTML
    if _INDEX_HTML is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web_ui.html")
        with open(path, "rb") as handle:
            _INDEX_HTML = handle.read()
    return _INDEX_HTML


class VoeDLRequestHandler(http.server.BaseHTTPRequestHandler):
    server_version = "voe-dl-web"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if getattr(self.server, "verbose", False):
            http.server.BaseHTTPRequestHandler.log_message(self, fmt, *args)

    def _route(self):
        path = unquote(urlsplit(self.path).path)
        if path != "/" and path.endswith("/"):
            path = path.rstrip("/")
        return path

    def _authorized(self):
        config = self.server.config
        if not config.auth_password:
            return True
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            decoded = base64.b64decode(header[6:].strip()).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return False
        user, separator, password = decoded.partition(":")
        if not separator:
            return False
        return (
            hmac.compare_digest(user.encode("utf-8"), config.auth_user.encode("utf-8"))
            and hmac.compare_digest(password.encode("utf-8"), config.auth_password.encode("utf-8"))
        )

    def _check_auth(self):
        if self._authorized():
            return True
        self.close_connection = True
        body = json.dumps({"error": "Authentication required"}).encode("utf-8")
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="voe-dl", charset="UTF-8"')
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self._write_body(body)
        return False

    def _write_body(self, body):
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_bytes(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self._write_body(body)

    def _send_json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _read_json(self):
        length_header = self.headers.get("Content-Length")
        try:
            length = int(length_header) if length_header else 0
        except ValueError:
            raise ValueError("Invalid Content-Length header")
        if length > MAX_BODY_BYTES:
            raise ValueError("Request body is too large")
        if length <= 0:
            return {}
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type and content_type != "application/json":
            raise ValueError("Content-Type must be application/json")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ValueError("Invalid JSON body")
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def do_GET(self):
        path = self._route()
        if path == "/api/health":
            self._send_json(200, {"ok": True})
            return
        if not self._check_auth():
            return
        if path in ("/", "/index.html"):
            try:
                body = _index_html()
            except OSError:
                self._send_json(500, {"error": "Web UI asset not found"})
                return
            self._send_bytes(200, body, "text/html; charset=utf-8")
            return
        if path == "/api/jobs":
            self._send_json(200, self.server.manager.list_jobs())
            return
        match = re.fullmatch(r"/api/jobs/(\d+)/log", path)
        if match:
            result = self.server.manager.get_log(int(match.group(1)))
            if result is None:
                self._send_json(404, {"error": "Job not found"})
            else:
                self._send_json(200, result)
            return
        self._send_json(404, {"error": "Not found"})

    def do_POST(self):
        path = self._route()
        if not self._check_auth():
            return
        manager = self.server.manager
        try:
            if path == "/api/jobs":
                data = self._read_json()
                urls = data.get("urls", data.get("url", ""))
                if isinstance(urls, (list, tuple)):
                    urls = "\n".join(str(item) for item in urls)
                if not isinstance(urls, str):
                    raise ValueError("'urls' must be a string or a list of strings")
                name = data.get("name")
                if name is not None and not isinstance(name, str):
                    raise ValueError("'name' must be a string")
                jobs = manager.add_jobs(urls, name)
                self._send_json(201, {"jobs": jobs, "stats": manager.stats()})
                return
            if path == "/api/jobs/clear":
                removed = manager.clear_finished()
                self._send_json(200, {"removed": removed, "stats": manager.stats()})
                return
            match = re.fullmatch(r"/api/jobs/(\d+)/(cancel|retry)", path)
            if match:
                job_id = int(match.group(1))
                action = match.group(2)
                if action == "cancel":
                    job = manager.cancel_job(job_id)
                    if job is None:
                        self._send_json(404, {"error": "Job not found"})
                    else:
                        self._send_json(200, {"job": job, "stats": manager.stats()})
                    return
                job = manager.retry_job(job_id)
                if job is None:
                    self._send_json(404, {"error": "Job not found"})
                else:
                    self._send_json(200, {"job": job, "stats": manager.stats()})
                return
            self.close_connection = True
            self._send_json(404, {"error": "Not found"})
        except ConflictError as exc:
            self.close_connection = True
            self._send_json(409, {"error": str(exc)})
        except ValueError as exc:
            self.close_connection = True
            self._send_json(400, {"error": str(exc)})
        except Exception:
            self.close_connection = True
            traceback.print_exc(file=sys.stderr)
            self._send_json(500, {"error": "Internal server error"})

    def do_DELETE(self):
        path = self._route()
        if not self._check_auth():
            return
        match = re.fullmatch(r"/api/jobs/(\d+)", path)
        if not match:
            self._send_json(404, {"error": "Not found"})
            return
        manager = self.server.manager
        job_id = int(match.group(1))
        try:
            removed = manager.remove_job(job_id)
        except ConflictError as exc:
            self._send_json(409, {"error": str(exc)})
            return
        if not removed:
            self._send_json(404, {"error": "Job not found"})
            return
        self._send_json(200, {"removed": job_id, "stats": manager.stats()})


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_bool(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in _TRUTHY


def build_parser():
    parser = argparse.ArgumentParser(description="voe-dl web queue server")
    parser.add_argument("--host", default=os.environ.get("VOE_DL_HOST", "0.0.0.0"),
                        help="Address to listen on (env: VOE_DL_HOST)")
    parser.add_argument("--port", type=int, default=_env_int("VOE_DL_PORT", 8080),
                        help="Port to listen on (env: VOE_DL_PORT)")
    parser.add_argument("--output-dir", default=os.environ.get("VOE_DL_OUTPUT_DIR", os.getcwd()),
                        help="Directory where videos are saved (env: VOE_DL_OUTPUT_DIR)")
    parser.add_argument("--data-dir", default=os.environ.get("VOE_DL_DATA_DIR", os.path.join(os.path.expanduser("~"), ".voe-dl")),
                        help="Directory for the persistent download queue (env: VOE_DL_DATA_DIR)")
    parser.add_argument("--temp-dir", default=os.environ.get("VOE_DL_TEMP_DIR") or None,
                        help="Directory for incomplete .part/.ytdl files (env: VOE_DL_TEMP_DIR; default: <data-dir>/tmp)")
    parser.add_argument("--max-concurrent", type=int, default=_env_int("VOE_DL_MAX_CONCURRENT", 1),
                        help="Number of downloads to run in parallel (env: VOE_DL_MAX_CONCURRENT)")
    parser.add_argument("--proxy", default=os.environ.get("VOE_DL_PROXY") or None,
                        help="HTTP/HTTPS proxy URL passed to the downloader (env: VOE_DL_PROXY)")
    parser.add_argument("--auth-user", default=os.environ.get("VOE_DL_AUTH_USER", ""),
                        help="Username for HTTP basic auth (env: VOE_DL_AUTH_USER)")
    parser.add_argument("--auth-password", default=os.environ.get("VOE_DL_AUTH_PASSWORD", ""),
                        help="Password for HTTP basic auth; setting it enables auth (env: VOE_DL_AUTH_PASSWORD)")
    parser.add_argument("--verbose", action="store_true", default=_env_bool("VOE_DL_LOG_REQUESTS"),
                        help="Log HTTP requests (env: VOE_DL_LOG_REQUESTS)")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if args.auth_user and not args.auth_password:
        print("[voe-dl-web] VOE_DL_AUTH_USER is set without VOE_DL_AUTH_PASSWORD; authentication is disabled.", file=sys.stderr)
    config = Config(
        output_dir=args.output_dir,
        data_dir=args.data_dir,
        host=args.host,
        port=args.port,
        max_concurrent=args.max_concurrent,
        proxy=args.proxy,
        auth_user=args.auth_user,
        auth_password=args.auth_password,
        verbose=args.verbose,
        temp_dir=args.temp_dir,
    )
    if config.proxy:
        session.proxies = {"http": config.proxy, "https": config.proxy}
    manager = QueueManager(config)
    manager.start()
    try:
        server = WebServer((config.host, config.port), VoeDLRequestHandler, manager)
    except OSError as exc:
        manager.stop()
        print("[voe-dl-web] Could not listen on %s:%d: %s" % (config.host, config.port, exc), file=sys.stderr)
        return 1

    def _request_shutdown(signum, frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _request_shutdown)
            except (ValueError, OSError):
                pass

    print("[voe-dl-web] Serving web UI on http://%s:%d" % (config.host, config.port))
    print("[voe-dl-web] Downloads: %s" % config.output_dir)
    print("[voe-dl-web] Temp files: %s" % config.temp_dir)
    print("[voe-dl-web] Data: %s (parallel downloads: %d)" % (config.data_dir, config.max_concurrent))
    if config.auth_password:
        print("[voe-dl-web] HTTP basic auth enabled (user: %s)" % config.auth_user)
    sys.stdout.flush()
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        manager.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
