"""Opt-in desktop diagnostics. Standard library only; no payload logging.

Records are JSON lines written on a background thread. Set
FAKEREMOTE_DIAGNOSTICS=1 to enable, or FAKEREMOTE_LOG_DIR to choose a folder.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import logging
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
import math
import os
from pathlib import Path
import queue
import re
import sys
import tempfile
import threading
import time
import traceback
from datetime import datetime, timezone
import uuid
import zipfile

DIAGNOSTIC_BUILD = os.environ.get("FAKEREMOTE_DIAGNOSTIC_BUILD") == "1" or (
    getattr(sys, "frozen", False)
    and (Path(sys._MEIPASS) / "diagnostic-build.txt").is_file()
)


def diagnostics_enabled() -> bool:
    default = "1" if DIAGNOSTIC_BUILD else "0"
    return os.environ.get("FAKEREMOTE_DIAGNOSTICS", default).strip().lower() in {"1", "true", "on", "yes"}


_MAX_FILE_BYTES = 5 * 1024 * 1024
_BACKUP_COUNT = 4
_MAX_RETAINED_BYTES = 25 * 1024 * 1024
_MAX_RETAINED_FILES = 20
_QUEUE_SIZE = 4096
_RUN_ID = uuid.uuid4().hex[:12]
_START_MONOTONIC = time.monotonic()
_STATE_LOCK = threading.RLock()
_STATE = None
_SHUTTING_DOWN = False
_ATEXIT_REGISTERED = False
_RAW_DEVICE_ID = re.compile(r"(?<![A-Za-z0-9])(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{8}-[0-9a-fA-F]{16})(?![A-Za-z0-9])")
_URL = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_WINDOWS_PATH = re.compile(r"[A-Za-z]:[\\/][^\r\n\"']+")
_REQUEST_PATH = re.compile(r"(?i)(url:\s*)/[^\s\"']*")
_UNIX_HOME_PATH = re.compile(r"/(?:Users|home|private/var/mobile|var/mobile)/[^\s\"']+")
_SECRET_FIELDS = {
    "password", "passwd", "token", "access_token", "authorization",
    "cookie", "clipboard", "clipboard_text", "clip_text", "text",
    "typed_text", "key", "keysym", "key_code", "key_value",
    "payload", "body", "contents", "content", "data",
}
_DEVICE_FIELDS = {"udid", "usb_udid", "device_udid", "serial", "serialnumber"}


def device_tag(value) -> str:
    """Stable short identifier suitable for a log, never the original UDID."""
    try:
        if value is None or value == "":
            return ""
        return "dev-" + hashlib.sha256(str(value).encode("utf-8", "replace")).hexdigest()[:12]
    except Exception:
        return "dev-unknown"


def new_session_id(prefix: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", str(prefix))[:24] or "session"
    return f"{safe}-{uuid.uuid4().hex[:12]}"


def _safe_text(value, limit=4000):
    text = str(value)
    text = _RAW_DEVICE_ID.sub(lambda match: device_tag(match.group(0)), text)
    text = _URL.sub(lambda match: match.group(0).split("/", 3)[0] + "//" + match.group(0).split("/", 3)[2].split("@")[-1].split("?", 1)[0] + "/[path redacted]", text)
    text = _WINDOWS_PATH.sub("[path redacted]", text)
    text = _REQUEST_PATH.sub(r"\1[path redacted]", text)
    text = _UNIX_HOME_PATH.sub("[path redacted]", text)
    return text if len(text) <= limit else text[:limit] + "...[truncated]"


def _safe_value(value, key="", depth=0):
    normalized = str(key).lower().replace("-", "_")
    if normalized in _DEVICE_FIELDS:
        return device_tag(value)
    if normalized in _SECRET_FIELDS or normalized.endswith("_password"):
        return "[redacted]"
    if depth > 5:
        return "[depth limit]"
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _safe_text(value)
    if isinstance(value, dict):
        return {
            _safe_text(k, 100): _safe_value(v, str(k), depth + 1)
            for k, v in list(value.items())[:60]
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_safe_value(v, depth=depth + 1) for v in list(value)[:60]]
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"type": type(value).__name__, "length": len(value)}
    return _safe_text(value, 1000)


class _JSONFormatter(logging.Formatter):
    def format(self, record):
        result = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "elapsed_ms": getattr(record, "elapsed_ms", round((time.monotonic() - _START_MONOTONIC) * 1000, 3)),
            "run_id": _RUN_ID,
            "pid": record.process,
            "thread": record.threadName,
            "level": record.levelname,
            "event": getattr(record, "event", record.getMessage()),
            "fields": getattr(record, "diagnostic_fields", {}),
        }
        trace = getattr(record, "diagnostic_traceback", None)
        if trace:
            result["traceback"] = trace
        return json.dumps(result, ensure_ascii=False, allow_nan=False, default=str)


def _prune_logs(directory, protected):
    try:
        files = []
        for path in directory.glob("fakeRemote-*.jsonl*"):
            try:
                stat = path.stat()
                if path.is_file():
                    files.append((stat.st_mtime, stat.st_size, path))
            except OSError:
                continue
        files.sort(key=lambda item: item[0])
        total = sum(size for _, size, _ in files)
        remaining = len(files)
        for _, size, path in files:
            if remaining <= _MAX_RETAINED_FILES and total <= _MAX_RETAINED_BYTES:
                break
            if path == protected:
                continue
            try:
                path.unlink()
            except OSError:
                continue
            total -= size
            remaining -= 1
    except Exception:
        pass


class _SafeFileHandler(RotatingFileHandler):
    def __init__(self, filename):
        super().__init__(filename, maxBytes=_MAX_FILE_BYTES, backupCount=_BACKUP_COUNT, encoding="utf-8")
        self.last_write_error = None

    def handleError(self, record):
        # A diagnostic failure must neither crash the app nor recursively log.
        error = sys.exc_info()[1]
        self.last_write_error = _safe_text(error) if error else "log write failed"

    def doRollover(self):
        super().doRollover()
        _prune_logs(Path(self.baseFilename).parent, Path(self.baseFilename))


class _BoundedQueueHandler(QueueHandler):
    def __init__(self, log_queue):
        super().__init__(log_queue)
        self._drop_lock = threading.Lock()
        self._dropped = 0
        self._dropped_total = 0

    def prepare(self, record):
        return record

    def enqueue(self, record):
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            with self._drop_lock:
                self._dropped += 1
                self._dropped_total += 1

    def total_dropped(self):
        with self._drop_lock:
            return self._dropped_total

    def take_dropped(self):
        with self._drop_lock:
            count, self._dropped = self._dropped, 0
            return count

    def handleError(self, record):
        pass


class _DiagnosticListener(QueueListener):
    def __init__(self, log_queue, sink, producer):
        super().__init__(log_queue, sink)
        self.sink = sink
        self.producer = producer

    def handle(self, record):
        try:
            dropped = self.producer.take_dropped()
            if dropped:
                report = logging.LogRecord("fakeRemote.diagnostics", logging.WARNING, __file__, 0, "diagnostic.records_dropped", (), None)
                report.event = "diagnostic.records_dropped"
                report.diagnostic_fields = {"count": dropped, "queue_capacity": self.queue.maxsize}
                self.sink.handle(report)
            barrier = getattr(record, "diagnostic_barrier", None)
            if barrier is not None:
                self.sink.flush()
                barrier.set()
                return
            super().handle(record)
        except Exception:
            barrier = getattr(record, "diagnostic_barrier", None)
            if barrier is not None:
                barrier.set()

    def enqueue_sentinel(self):
        # QueueListener's default put_nowait can fail when closing a full queue.
        self.queue.put(self._sentinel)


class _DiagnosticState:
    pass


def _default_log_directory():
    local = os.environ.get("LOCALAPPDATA")
    return Path(local) / "fakeRemote" / "logs" if local else Path.home() / ".fakeremote" / "logs"


def init_diagnostics() -> str:
    """Initialize once; return the active JSONL path or an empty string."""
    global _STATE, _ATEXIT_REGISTERED
    try:
        with _STATE_LOCK:
            if _STATE is not None:
                return str(_STATE.path)
            if _SHUTTING_DOWN or not diagnostics_enabled():
                return ""
            requested = os.environ.get("FAKEREMOTE_LOG_DIR")
            primary = Path(requested) if requested else _default_log_directory()
            fallback = Path(tempfile.gettempdir()) / "fakeRemote" / "logs"
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            name = f"fakeRemote-{stamp}-{os.getpid()}-{_RUN_ID}.jsonl"
            failures = []
            sink = None
            for directory in dict.fromkeys((primary, fallback)):
                try:
                    directory.mkdir(parents=True, exist_ok=True)
                    path = directory / name
                    sink = _SafeFileHandler(path)
                    break
                except Exception as exc:
                    failures.append({"error_type": type(exc).__name__, "error": _safe_text(exc)})
            if sink is None:
                return ""
            sink.setFormatter(_JSONFormatter())
            log_queue = queue.Queue(maxsize=_QUEUE_SIZE)
            producer = _BoundedQueueHandler(log_queue)
            logger = logging.getLogger(f"fakeRemote.diagnostics.{_RUN_ID}")
            logger.setLevel(logging.DEBUG)
            logger.propagate = False
            logger.addHandler(producer)
            listener = _DiagnosticListener(log_queue, sink, producer)
            state = _DiagnosticState()
            state.path, state.sink, state.logger = path, sink, logger
            state.producer, state.listener = producer, listener
            state.old_sys_hook = sys.excepthook
            state.old_thread_hook = getattr(threading, "excepthook", None)
            state.old_unraisable_hook = getattr(sys, "unraisablehook", None)

            def sys_hook(exc_type, exc_value, exc_traceback):
                diag_exception("crash.unhandled", exc_value)
                flush_diagnostics(2.0)
                state.old_sys_hook(exc_type, exc_value, exc_traceback)

            def thread_hook(args):
                diag_exception("crash.thread", args.exc_value, exception_thread=getattr(args.thread, "name", None))
                if state.old_thread_hook is not None:
                    state.old_thread_hook(args)

            def unraisable_hook(args):
                diag_exception("crash.unraisable", args.exc_value, err_msg=args.err_msg, object_type=type(args.object).__name__)
                if state.old_unraisable_hook is not None:
                    state.old_unraisable_hook(args)

            state.sys_hook, state.thread_hook = sys_hook, thread_hook
            state.unraisable_hook = unraisable_hook
            listener.start()
            _STATE = state
            sys.excepthook = sys_hook
            if state.old_thread_hook is not None:
                threading.excepthook = thread_hook
            if state.old_unraisable_hook is not None:
                sys.unraisablehook = unraisable_hook
            if not _ATEXIT_REGISTERED:
                atexit.register(shutdown_diagnostics)
                _ATEXIT_REGISTERED = True
            _prune_logs(path.parent, path)
            diag("diagnostic.started", python=sys.version.split()[0], frozen=bool(getattr(sys, "frozen", False)), queue_capacity=_QUEUE_SIZE, max_file_bytes=_MAX_FILE_BYTES, backup_count=_BACKUP_COUNT, using_fallback=path.parent != primary, initialization_failures=failures)
            return str(path)
    except Exception:
        return ""


def get_log_dir() -> str:
    path = init_diagnostics()
    return str(Path(path).parent) if path else str(Path(os.environ.get("FAKEREMOTE_LOG_DIR") or _default_log_directory()))


def _emit(event, level, fields, trace=None):
    try:
        if not init_diagnostics():
            return
        state = _STATE
        if state is None or _SHUTTING_DOWN:
            return
        numeric_level = getattr(logging, str(level).upper(), logging.INFO)
        if not isinstance(numeric_level, int):
            numeric_level = logging.INFO
        safe_event = _safe_text(event, 200)
        record = state.logger.makeRecord(state.logger.name, numeric_level, __file__, 0, safe_event, (), None)
        record.event = safe_event
        record.elapsed_ms = round((time.monotonic() - _START_MONOTONIC) * 1000, 3)
        record.diagnostic_fields = _safe_value(fields)
        record.diagnostic_traceback = _safe_text(trace, 16000) if trace else None
        state.logger.handle(record)
    except Exception:
        pass


def diag(event: str, *, level: str = "INFO", **fields) -> None:
    _emit(event, level, fields)


def diag_exception(event: str, exc: BaseException | None = None, **fields) -> None:
    if _STATE is None and not diagnostics_enabled():
        return
    try:
        if exc is None:
            exc = sys.exc_info()[1]
        if exc is not None:
            fields.setdefault("error_type", type(exc).__name__)
            fields.setdefault("error", _safe_text(exc))
            for attribute in ("errno", "winerror"):
                value = getattr(exc, attribute, None)
                if value is not None:
                    fields.setdefault(attribute, value)
            # Traceback source lines can contain clipboard contents or embedded
            # paths. Keep the actionable stack locations without source/locals.
            locations = [
                f'  File "{Path(frame.filename).name}", line {frame.lineno}, in {frame.name}\n'
                for frame in traceback.extract_tb(exc.__traceback__)
            ]
            trace = "Traceback (most recent call last):\n" + "".join(locations) + f"{type(exc).__name__}: {_safe_text(exc)}"
        else:
            trace = None
        _emit(event, "ERROR", fields, trace)
    except Exception:
        pass


def flush_diagnostics(timeout: float = 5.0) -> bool:
    """Wait for records queued before this call, without logging a barrier."""
    try:
        state = _STATE
        if state is None:
            return True
        if threading.current_thread() is state.listener._thread:
            state.sink.flush()
            return True
        barrier = threading.Event()
        record = logging.LogRecord("fakeRemote.diagnostics", logging.DEBUG, __file__, 0, "flush", (), None)
        record.diagnostic_barrier = barrier
        deadline = time.monotonic() + max(0, timeout)
        state.producer.queue.put(record, timeout=max(0, timeout))
        return barrier.wait(max(0, deadline - time.monotonic()))
    except Exception:
        return False


def export_diagnostics(destination: str) -> str:
    """Export retained JSONL logs to a ZIP. Raises on an export failure."""
    path = init_diagnostics()
    if not path:
        raise RuntimeError("Diagnostic logging is disabled or its folder is unavailable")
    if not flush_diagnostics():
        raise TimeoutError("Timed out waiting for diagnostic logs to flush")
    state = _STATE
    destination_path = Path(destination)
    if destination_path.suffix.lower() != ".zip":
        destination_path = destination_path.with_suffix(".zip")
    with state.sink.lock:
        state.sink.flush()
        paths = sorted(state.path.parent.glob("fakeRemote-*.jsonl*"))
        with zipfile.ZipFile(destination_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            dropped = state.producer.total_dropped()
            manifest = {
                "run_id": _RUN_ID,
                "exported_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "flush_completed": True,
                "known_record_loss": bool(state.sink.last_write_error or dropped),
                "last_write_error": state.sink.last_write_error,
                "queue_dropped_records": dropped,
                "retained_log_files": len(paths),
                "note": "Best-effort capture; rotated logs may omit older events.",
            }
            archive.writestr("diagnostic-manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            for source in paths:
                if source.is_file():
                    archive.write(source, arcname=source.name)
    return str(destination_path)


def shutdown_diagnostics() -> None:
    global _SHUTTING_DOWN
    try:
        with _STATE_LOCK:
            if _SHUTTING_DOWN:
                return
            state = _STATE
            if state is None:
                return
            diag("diagnostic.stopped")
            _SHUTTING_DOWN = True
            state.logger.removeHandler(state.producer)
            if sys.excepthook is state.sys_hook:
                sys.excepthook = state.old_sys_hook
            if getattr(threading, "excepthook", None) is state.thread_hook:
                threading.excepthook = state.old_thread_hook
            if getattr(sys, "unraisablehook", None) is state.unraisable_hook:
                sys.unraisablehook = state.old_unraisable_hook
        state.listener.stop()
        state.sink.flush()
        state.sink.close()
        state.producer.close()
    except Exception:
        pass
