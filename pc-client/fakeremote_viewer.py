import os
import re
import sys
import json
import time
import queue
import struct
import socket
import shutil
import ctypes
import zipfile
import tempfile
import threading
import ctypes.wintypes as wt
import subprocess
import urllib.parse
import platform
from datetime import datetime, timezone
from pathlib import Path

from diagnostic_log import (
    DIAGNOSTIC_BUILD, diag, diag_exception, device_tag, export_diagnostics, get_log_dir,
    init_diagnostics, new_session_id, shutdown_diagnostics, flush_diagnostics,
)

DIAGNOSTICS_ACTIVE = bool(init_diagnostics())

import requests
from PySide6.QtCore import Qt, QEvent, QTimer, QPoint, QRect, QSize, Signal, QThread, QUrl, qInstallMessageHandler
from PySide6.QtGui import (
    QDragEnterEvent,
    QDropEvent,
    QWindow,
    QCursor,
    QIcon,
    QPixmap,
    QPainter,
    QColor,
    QPen,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QKeySequence,
    QDesktopServices,
)
from PySide6.QtWidgets import (
    QApplication,
    QMainWindow,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QComboBox,
    QPushButton,
    QProgressBar,
    QDialog,
    QLineEdit,
    QCheckBox,
    QTextEdit,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
    QFileDialog,
    QMessageBox,
    QToolButton,
    QSizePolicy,
    QFrame,
    QKeySequenceEdit,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from trollvnc_plus import (
    USBPortForwarder,
    ScanDevicesWorker,
    UploadWorker,
    DownloadWorker,
    usbmux_list_usb_devices,
    usbmux_connect_device,
    find_ffmpeg,
    find_tightvnc,
    format_bytes,
)
from native_vnc_widget import NativeVNCViewport

WINDOWS_VERSION = "2.0.7"
DIAGNOSTIC_REVISION = "vpn-usb-reconnect-2"


def _diagnostic_http_call(call, method: str, url: str, **kwargs):
    if not DIAGNOSTICS_ACTIVE:
        return call(url, **kwargs)
    request_id = new_session_id("http")
    fields = dict(request_id=request_id, method=method.upper(), timeout=kwargs.get("timeout"),
                  stream=bool(kwargs.get("stream")))
    try:
        endpoint = urllib.parse.urlsplit(url)
        fields.update(host=endpoint.hostname, path=endpoint.path)
        fields["port"] = endpoint.port
    except Exception as exc:
        fields["endpoint_metadata_error"] = type(exc).__name__
    started = time.monotonic()
    diag("http.begin", **fields)
    try:
        response = call(url, **kwargs)
    except Exception as exc:
        diag_exception("http.failed", exc, elapsed_ms=round((time.monotonic() - started) * 1000, 1), **fields)
        raise
    diag("http.response", level="WARNING" if response.status_code >= 400 else "INFO",
         status=response.status_code, elapsed_ms=round((time.monotonic() - started) * 1000, 1), **fields)
    return response


def _diagnostic_get(url: str, **kwargs):
    return _diagnostic_http_call(requests.get, "GET", url, **kwargs)


class _DiagnosticHTTPSession(requests.Session):
    def request(self, method, url, **kwargs):
        parent_request = super().request
        return _diagnostic_http_call(
            lambda endpoint, **options: parent_request(method, endpoint, **options),
            method, url, **kwargs,
        )


def _diagnostic_device(dev):
    if not isinstance(dev, dict):
        return None
    return {
        "mode": dev.get("mode"), "device_id": dev.get("device_id"),
        "device_tag": device_tag(dev.get("udid") or dev.get("key")),
        "ip": dev.get("ip"), "vnc": dev.get("vnc"), "media": dev.get("media"),
    }

user32 = ctypes.windll.user32
user32.WindowFromPoint.argtypes = [wt.POINT]
user32.WindowFromPoint.restype = wt.HWND
user32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
user32.GetAncestor.restype = wt.HWND
user32.IsIconic.argtypes = [wt.HWND]
user32.IsIconic.restype = wt.BOOL
user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
user32.GetCursorPos.restype = wt.BOOL
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wt.HWND
user32.RegisterHotKey.argtypes = [wt.HWND, ctypes.c_int, wt.UINT, wt.UINT]
user32.RegisterHotKey.restype = wt.BOOL
user32.UnregisterHotKey.argtypes = [wt.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wt.BOOL
user32.GetClipboardSequenceNumber.argtypes = []
user32.GetClipboardSequenceNumber.restype = wt.DWORD
user32.OpenClipboard.argtypes = [wt.HWND]
user32.OpenClipboard.restype = wt.BOOL
user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = wt.BOOL
user32.IsClipboardFormatAvailable.argtypes = [wt.UINT]
user32.IsClipboardFormatAvailable.restype = wt.BOOL
user32.GetClipboardData.argtypes = [wt.UINT]
user32.GetClipboardData.restype = wt.HANDLE
CF_BITMAP = 2
CF_DIB = 8
CF_UNICODETEXT = 13
CF_HDROP = 15
CF_DIBV5 = 17
GA_ROOT = 2
WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000
HOTKEY_ID_QR = 9001
HOTKEY_ID_CAPCUT = 9002
HOTKEY_ID_SHOT = 9003
kernel32 = ctypes.windll.kernel32
kernel32.GlobalLock.argtypes = [wt.HANDLE]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wt.HANDLE]
kernel32.GlobalUnlock.restype = wt.BOOL
try:
    winmm = ctypes.windll.winmm
    winmm.timeBeginPeriod.argtypes = [wt.UINT]
    winmm.timeBeginPeriod.restype = wt.UINT
    winmm.timeEndPeriod.argtypes = [wt.UINT]
    winmm.timeEndPeriod.restype = wt.UINT
except Exception:
    winmm = None
GWL_STYLE = -16
GWL_EXSTYLE = -20
WS_CAPTION = 0x00C00000
WS_BORDER = 0x00800000
WS_DLGFRAME = 0x00400000
WS_THICKFRAME = 0x00040000
WS_MINIMIZEBOX = 0x00020000
WS_MAXIMIZEBOX = 0x00010000
WS_SYSMENU = 0x00080000
WS_EX_CLIENTEDGE = 0x00000200
WS_EX_WINDOWEDGE = 0x00000100
WS_EX_DLGMODALFRAME = 0x00000001
WS_EX_STATICEDGE = 0x00020000
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
SWP_FRAMECHANGED = 0x0020
VK_LBUTTON = 0x01
WM_SIZING = 0x0214
WM_EXITSIZEMOVE = 0x0232
WMSZ_LEFT = 1
WMSZ_RIGHT = 2
WMSZ_TOP = 3
WMSZ_TOPLEFT = 4
WMSZ_TOPRIGHT = 5
WMSZ_BOTTOM = 6
WMSZ_BOTTOMLEFT = 7
WMSZ_BOTTOMRIGHT = 8


def probe_rfb_aspect(host: str, port: int) -> float | None:
    """Quickly read iPhone framebuffer width/height via RFB ServerInit (<10ms over USB)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(1.0)
    try:
        s.connect((host, port))
        ver = s.recv(12)
        if not ver.startswith(b"RFB "):
            return None
        s.sendall(ver)
        nsec = s.recv(1)
        if not nsec or nsec[0] == 0:
            return None
        types = s.recv(nsec[0])
        if 1 not in types:
            return None
        s.sendall(b"\x01")
        if s.recv(4) != b"\x00\x00\x00\x00":
            return None
        s.sendall(b"\x01")
        init = s.recv(24)
        if len(init) >= 4:
            w = int.from_bytes(init[0:2], "big")
            h = int.from_bytes(init[2:4], "big")
            if w > 0 and h > 0:
                return w / h
    except Exception:
        return None
    finally:
        s.close()
    return None


def find_hwnd_for_pid(pid: int) -> int | None:
    """Find top-level visible window belonging to a given PID."""
    found = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def enum_cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        proc_id = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
        if proc_id.value == pid:
            length = user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
            if "TightVNC" in title or "fakeRemote" in title or "TrollVNC" in title or length > 0:
                found.append((hwnd, title))
        return True

    user32.EnumWindows(enum_cb, 0)
    if not found:
        return None
    for hwnd, title in found:
        if "TightVNC Viewer" in title:
            return hwnd
    return found[0][0]


# ---------------------------------------------------------------------------
# Full PC Keyboard -> RFB USB Client (0ms latency, zero HWND focus issues)
# ---------------------------------------------------------------------------

QT_KEY_TO_KEYSYM = {
    Qt.Key_Return: 0xFF0D,
    Qt.Key_Enter: 0xFF0D,
    Qt.Key_Backspace: 0xFF08,
    Qt.Key_Delete: 0xFFFF,
    Qt.Key_Tab: 0xFF09,
    Qt.Key_Backtab: 0xFF09,
    Qt.Key_Escape: 0xFF1B,
    Qt.Key_Home: 0xFF50,
    Qt.Key_End: 0xFF57,
    Qt.Key_PageUp: 0xFF55,
    Qt.Key_PageDown: 0xFF56,
    Qt.Key_Left: 0xFF51,
    Qt.Key_Up: 0xFF52,
    Qt.Key_Right: 0xFF53,
    Qt.Key_Down: 0xFF54,
    Qt.Key_Space: 0x0020,
    Qt.Key_Shift: 0xFFE1,
    Qt.Key_Control: 0xFFE3,
    Qt.Key_Alt: 0xFFE9,
    Qt.Key_Meta: 0xFFEB,
    Qt.Key_CapsLock: 0xFFE5,
    Qt.Key_Insert: 0xFF63,
}
for _i in range(1, 13):
    QT_KEY_TO_KEYSYM[getattr(Qt, f"Key_F{_i}")] = 0xFFBD + _i


def qt_event_to_keysym(event) -> int | None:
    key = event.key()
    if key in QT_KEY_TO_KEYSYM:
        return QT_KEY_TO_KEYSYM[key]
    if (event.modifiers() & Qt.ControlModifier) and (Qt.Key_A <= key <= Qt.Key_Z):
        return ord("a") + (key - Qt.Key_A)
    txt = event.text()
    if txt and len(txt) == 1:
        cp = ord(txt)
        if 0x20 <= cp <= 0x7E:
            return cp
    if 0x20 <= key <= 0x7E:
        if Qt.Key_A <= key <= Qt.Key_Z and not (event.modifiers() & Qt.ShiftModifier):
            return ord("a") + (key - Qt.Key_A)
        return key
    return None


class PersistentRFBKeyboard:
    """Dedicated persistent RFB connection for 0ms full-keyboard forwarding over USB/LAN."""

    def __init__(self):
        self._host = ""
        self._port = 0
        self._sock: socket.socket | None = None
        self._q: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._held: set[int] = set()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def set_target(self, host: str, port: int):
        if host == self._host and port == self._port:
            return
        self._host = host
        self._port = port
        self._q.put(("reconnect", None))

    def send_key(self, keysym: int, down: bool):
        if down:
            self._held.add(keysym)
        else:
            self._held.discard(keysym)
        self._q.put(("key", (keysym, down)))

    def release_all(self):
        for ks in list(self._held):
            self._q.put(("key", (ks, False)))
        self._held.clear()

    def release_modifiers(self):
        """Force-send KEY UP for all modifier keys so Alt+Tab / window switches never leave Alt/Ctrl/Shift stuck on iOS."""
        self.release_all()
        for ks in (0xFFE3, 0xFFE4, 0xFFE9, 0xFFEA, 0xFFE1, 0xFFE2, 0xFFE7, 0xFFE8, 0xFFEB, 0xFFEC):
            self._q.put(("key", (ks, False)))

    def close(self):
        self._stop.set()
        self._q.put(("stop", None))

    def _close_sock(self):
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _connect(self) -> bool:
        self._close_sock()
        if not self._host or not self._port:
            return False
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(3.0)
        try:
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            s.connect((self._host, self._port))
            ver = s.recv(12)
            if not ver.startswith(b"RFB "):
                s.close()
                return False
            s.sendall(ver)
            nsec = s.recv(1)[0]
            types = s.recv(nsec)
            if 1 not in types:
                s.close()
                return False
            s.sendall(b"\x01")
            if s.recv(4) != b"\x00\x00\x00\x00":
                s.close()
                return False
            s.sendall(b"\x01")
            init = s.recv(24)
            nlen = int.from_bytes(init[20:24], "big")
            if nlen > 0:
                s.recv(nlen)
            s.settimeout(0.05)
            self._sock = s
            return True
        except Exception:
            try:
                s.close()
            except OSError:
                pass
            return False

    def _loop(self):
        while not self._stop.is_set():
            try:
                cmd, val = self._q.get(timeout=0.4)
            except queue.Empty:
                if self._sock:
                    try:
                        self._sock.recv(4096)
                    except (socket.timeout, BlockingIOError):
                        pass
                    except OSError:
                        self._close_sock()
                continue

            if cmd == "stop":
                break
            elif cmd == "reconnect":
                self._close_sock()
                self._connect()
            elif cmd == "key":
                ks, down = val
                if not self._sock and not self._connect():
                    continue
                pkt = struct.pack(">BBHI", 4, 1 if down else 0, 0, ks)
                try:
                    self._sock.sendall(pkt)
                except OSError:
                    if self._connect():
                        try:
                            self._sock.sendall(pkt)
                        except OSError:
                            self._close_sock()
        self._close_sock()


# ---------------------------------------------------------------------------
# CapCut Auto-Send Folder Watcher & Persistent Config
# ---------------------------------------------------------------------------

CAPCUT_VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm"}
CAPCUT_MP4_EXTS = {".mp4", ".mov", ".m4v"}
CAPCUT_IGNORE_EXTS = {".tmp", ".part", ".crdownload", ".downloading"}

kernel32 = ctypes.windll.kernel32
kernel32.CreateFileW.argtypes = [
    wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE
]
kernel32.CreateFileW.restype = wt.HANDLE
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.CloseHandle.restype = wt.BOOL
kernel32.FindFirstChangeNotificationW.argtypes = [wt.LPCWSTR, wt.BOOL, wt.DWORD]
kernel32.FindFirstChangeNotificationW.restype = wt.HANDLE
kernel32.FindNextChangeNotification.argtypes = [wt.HANDLE]
kernel32.FindNextChangeNotification.restype = wt.BOOL
kernel32.FindCloseChangeNotification.argtypes = [wt.HANDLE]
kernel32.FindCloseChangeNotification.restype = wt.BOOL
kernel32.CreateEventW.argtypes = [wt.LPVOID, wt.BOOL, wt.BOOL, wt.LPCWSTR]
kernel32.CreateEventW.restype = wt.HANDLE
kernel32.SetEvent.argtypes = [wt.HANDLE]
kernel32.SetEvent.restype = wt.BOOL
kernel32.WaitForMultipleObjects.argtypes = [wt.DWORD, ctypes.POINTER(wt.HANDLE), wt.BOOL, wt.DWORD]
kernel32.WaitForMultipleObjects.restype = wt.DWORD

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x80
INVALID_HANDLE_VALUE = wt.HANDLE(-1).value
FILE_NOTIFY_CHANGE_FILE_NAME = 0x00000001
FILE_NOTIFY_CHANGE_SIZE = 0x00000008
FILE_NOTIFY_CHANGE_LAST_WRITE = 0x00000010
WAIT_OBJECT_0 = 0x00000000
INFINITE = 0xFFFFFFFF


def _config_path() -> Path:
    return Path.home() / ".fakeremote_config.json"


def _detect_capcut_export_dir() -> tuple[str, str]:
    """Auto-detect CapCut / JianyingPro Desktop export directory from Windows Registry."""
    if sys.platform == "win32":
        try:
            import winreg
            candidates = (
                (r"Software\Bytedance\CapCut\Modules\Export", "CapCut"),
                (r"Software\Bytedance\JianyingPro\Modules\Export", "JianyingPro"),
            )
            for subkey, label in candidates:
                try:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as key:
                        val, _ = winreg.QueryValueEx(key, "ExportPath")
                        if isinstance(val, str) and val.strip():
                            norm = os.path.normpath(val.strip())
                            if os.path.isdir(norm):
                                return norm, label
                except OSError:
                    continue
        except Exception:
            pass
    return "", ""


def _default_capcut_dir() -> str:
    detected, _ = _detect_capcut_export_dir()
    if detected:
        return detected
    videos = Path.home() / "Videos"
    if videos.is_dir():
        return str(videos)
    return str(Path.home())


def _is_file_unlocked(path: str) -> bool:
    """Strict Win32 exclusive-open check: returns True ONLY if no process (CapCut/muxer) holds ANY handle."""
    handle = kernel32.CreateFileW(
        path,
        GENERIC_READ | GENERIC_WRITE,
        0,  # dwShareMode=0 -> fail if ANY other process has the file open for read or write
        None,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if handle == INVALID_HANDLE_VALUE:
        return False
    kernel32.CloseHandle(handle)
    return True


def _is_mp4_container_complete(path: str) -> bool:
    """Walk top-level ISOBMFF (MP4/MOV) boxes in <1ms to verify final muxing/packaging is 100% done.
    Ensures 'ftyp' and 'moov' (index/metadata written at final step) both exist and no box is truncated."""
    try:
        file_size = os.path.getsize(path)
        if file_size < 32:
            return False
        has_ftyp = False
        has_moov = False
        offset = 0
        with open(path, "rb") as fp:
            while offset + 8 <= file_size:
                fp.seek(offset)
                hdr = fp.read(8)
                if len(hdr) < 8:
                    return False
                size, box_type = struct.unpack(">I4s", hdr)
                if size == 1:
                    ext_hdr = fp.read(8)
                    if len(ext_hdr) < 8:
                        return False
                    size = struct.unpack(">Q", ext_hdr)[0]
                    if size < 16:
                        return False
                elif size == 0:
                    # Box extends to EOF — only valid if moov is already present (not an unfinished mdat)
                    if box_type == b"moov":
                        has_moov = True
                    offset = file_size
                    break
                elif size < 8:
                    return False

                if offset + size > file_size:
                    return False  # Truncated / still writing or packaging

                if box_type == b"ftyp":
                    has_ftyp = True
                elif box_type == b"moov" and size > 16:
                    has_moov = True
                offset += size

        return has_ftyp and has_moov and offset == file_size
    except OSError:
        return False


def _is_video_finalized(path: str) -> bool:
    """Verify BOTH: (1) CapCut released all file handles, and (2) video container is fully packaged."""
    if not _is_file_unlocked(path):
        return False
    ext = os.path.splitext(path)[1].lower()
    if ext in CAPCUT_MP4_EXTS:
        return _is_mp4_container_complete(path)
    # For non-MP4 (.mkv/.avi/.webm), verify with ffprobe if available
    ffmpeg = find_ffmpeg()
    if ffmpeg:
        ffprobe = str(Path(ffmpeg).with_name("ffprobe.exe"))
        if os.path.isfile(ffprobe):
            try:
                res = subprocess.run(
                    [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", path],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=3,
                    creationflags=0x08000000,
                )
                if res.returncode != 0:
                    return False
                dur = float(res.stdout.decode("utf-8", "ignore").strip() or "0")
                return dur > 0
            except Exception:
                return False
    return True


class CapCutFolderWatcher:
    """Event-driven (0% idle CPU) CapCut export folder watcher using Windows kernel notifications."""

    def __init__(self, folder: str = "", include_subfolders: bool = True):
        self.folder = folder
        self.include_subfolders = include_subfolders
        self._seen: dict[str, tuple[int, int]] = {}
        self._pending: dict[str, dict] = {}
        self._stop_event: int | None = None
        self._thread: threading.Thread | None = None

    def configure(self, folder: str, include_subfolders: bool = True):
        self.folder = folder.strip()
        self.include_subfolders = include_subfolders
        self.reset_baseline()

    def has_pending(self) -> bool:
        return bool(self._pending)

    def start_listening(self, on_change_cb):
        """Sleep at 0% CPU in kernel WaitForMultipleObjects until CapCut creates/writes a file."""
        self.stop_listening()
        if not self.folder or not os.path.isdir(self.folder):
            return
        stop_ev = kernel32.CreateEventW(None, True, False, None)
        if not stop_ev:
            return
        self._stop_event = stop_ev
        watch_dir = self.folder
        watch_sub = bool(self.include_subfolders)

        def _worker():
            flags = FILE_NOTIFY_CHANGE_FILE_NAME | FILE_NOTIFY_CHANGE_SIZE | FILE_NOTIFY_CHANGE_LAST_WRITE
            chg = kernel32.FindFirstChangeNotificationW(watch_dir, watch_sub, flags)
            if chg == INVALID_HANDLE_VALUE or not chg:
                kernel32.CloseHandle(stop_ev)
                return
            handles = (wt.HANDLE * 2)(stop_ev, chg)
            try:
                while True:
                    res = kernel32.WaitForMultipleObjects(2, handles, False, INFINITE)
                    if res == WAIT_OBJECT_0:
                        break  # Stop requested
                    if res == WAIT_OBJECT_0 + 1:
                        try:
                            on_change_cb()
                        except Exception:
                            pass
                        if not kernel32.FindNextChangeNotification(chg):
                            break
                    else:
                        break
            finally:
                kernel32.FindCloseChangeNotification(chg)
                kernel32.CloseHandle(stop_ev)

        self._thread = threading.Thread(target=_worker, daemon=True)
        self._thread.start()

    def stop_listening(self):
        ev = self._stop_event
        self._stop_event = None
        if ev:
            try:
                kernel32.SetEvent(ev)
            except Exception:
                pass
        self._thread = None

    def _iter_video_files(self) -> list[tuple[str, int, int]]:
        results: list[tuple[str, int, int]] = []
        if not self.folder or not os.path.isdir(self.folder):
            return results

        def _scan(directory: str, depth: int):
            try:
                with os.scandir(directory) as it:
                    for entry in it:
                        name = entry.name
                        if name.startswith(".") or name.startswith("~"):
                            continue
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if self.include_subfolders and depth < 2:
                                    _scan(entry.path, depth + 1)
                                continue
                            if not entry.is_file(follow_symlinks=False):
                                continue
                            ext = os.path.splitext(name)[1].lower()
                            if ext in CAPCUT_IGNORE_EXTS or ext not in CAPCUT_VIDEO_EXTS:
                                continue
                            st = entry.stat(follow_symlinks=False)
                            results.append((entry.path, st.st_size, st.st_mtime_ns))
                        except OSError:
                            continue
            except OSError:
                pass

        _scan(self.folder, 0)
        return results

    def reset_baseline(self):
        self._seen.clear()
        self._pending.clear()
        for path, size, mtime_ns in self._iter_video_files():
            self._seen[path] = (size, mtime_ns)

    def poll(self) -> tuple[list[str], list[str]]:
        """Returns (newly_rendering_paths, ready_to_send_paths)."""
        rendering: list[str] = []
        ready: list[str] = []
        current_paths: set[str] = set()

        for path, size, mtime_ns in self._iter_video_files():
            current_paths.add(path)
            prev = self._seen.get(path)
            if prev is not None:
                prev_size, prev_mtime = prev
                if mtime_ns <= prev_mtime and size == prev_size:
                    continue
                # File was overwritten by a new CapCut export -> track it again
                self._seen.pop(path, None)

            info = self._pending.get(path)
            if info is None:
                self._pending[path] = {"size": size, "mtime": mtime_ns, "stable": 0}
                rendering.append(path)
                continue

            if info["size"] == size and info["mtime"] == mtime_ns and size > 0:
                info["stable"] += 1
                if info["stable"] >= 2 and _is_video_finalized(path):
                    self._seen[path] = (size, mtime_ns)
                    self._pending.pop(path, None)
                    ready.append(path)
            else:
                info["size"] = size
                info["mtime"] = mtime_ns
                info["stable"] = 0

        # Prune cancelled/deleted pending files
        for p in list(self._pending.keys()):
            if p not in current_paths:
                self._pending.pop(p, None)

        return rendering, ready


_SPECIAL_VK_MAP = {
    "SPACE": 0x20, "INS": 0x2D, "INSERT": 0x2D, "DEL": 0x2E, "DELETE": 0x2E,
    "HOME": 0x24, "END": 0x23, "PGUP": 0x21, "PAGEUP": 0x21, "PGDOWN": 0x22, "PAGEDOWN": 0x22,
    "UP": 0x26, "DOWN": 0x28, "LEFT": 0x25, "RIGHT": 0x27, "TAB": 0x09,
    "RETURN": 0x0D, "ENTER": 0x0D, "BACKSPACE": 0x08, "PRINT": 0x2C,
    "`": 0xC0, "-": 0xBD, "=": 0xBB, "[": 0xDB, "]": 0xDD, ";": 0xBA,
    "'": 0xDE, ",": 0xBC, ".": 0xBE, "/": 0xBF, "\\": 0xDC,
}


def _parse_hotkey_win32(seq_str: str) -> tuple[int, int] | None:
    """Convert a Qt shortcut string like 'F8', 'F1', or 'Ctrl+Shift+Q' into Win32 (modifiers, vk)."""
    s = (seq_str or "").strip()
    if not s:
        return None
    parts = [p.strip() for p in s.split("+") if p.strip()]
    if not parts:
        return None
    mods = MOD_NOREPEAT
    key_tok = parts[-1].upper()
    for p in parts[:-1]:
        u = p.upper()
        if u in ("CTRL", "CONTROL"):
            mods |= MOD_CONTROL
        elif u == "ALT":
            mods |= MOD_ALT
        elif u == "SHIFT":
            mods |= MOD_SHIFT
        elif u in ("META", "WIN", "SUPER"):
            mods |= MOD_WIN
    vk = 0
    if len(key_tok) == 1 and ("A" <= key_tok <= "Z" or "0" <= key_tok <= "9"):
        vk = ord(key_tok)
    elif key_tok.startswith("F") and key_tok[1:].isdigit():
        fn = int(key_tok[1:])
        if 1 <= fn <= 24:
            vk = 0x70 + (fn - 1)
    elif key_tok in _SPECIAL_VK_MAP:
        vk = _SPECIAL_VK_MAP[key_tok]
    if vk == 0:
        return None
    return mods, vk


def _make_qr_icon() -> QIcon:
    """Draw a crisp 24x24 QR-code toolbar icon with zero external assets."""
    pm = QPixmap(24, 24)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, False)
    fg = QColor("#e2e8f0")
    p.setPen(Qt.NoPen)
    p.setBrush(fg)

    def _finder(x: int, y: int):
        p.fillRect(x, y, 7, 7, fg)
        p.setCompositionMode(QPainter.CompositionMode_Clear)
        p.fillRect(x + 1, y + 1, 5, 5, Qt.transparent)
        p.setCompositionMode(QPainter.CompositionMode_SourceOver)
        p.fillRect(x + 2, y + 2, 3, 3, fg)

    _finder(2, 2)
    _finder(15, 2)
    _finder(2, 15)
    # Data modules
    for mx, my in (
        (11, 3), (11, 7), (11, 11), (11, 15), (11, 19),
        (3, 11), (7, 11), (15, 11), (19, 11),
        (15, 15), (19, 15), (17, 17), (15, 19), (19, 19),
    ):
        p.fillRect(mx, my, 2, 2, fg)
    p.end()
    return QIcon(pm)


def _make_capcut_icon() -> QIcon:
    """Fallback crisp CapCut ribbon logo (white rounded square + black CapCut mark)."""
    pm = QPixmap(24, 24)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor("#ffffff"))
    p.drawRoundedRect(1, 1, 22, 22, 5, 5)
    pen = QPen(QColor("#0b0f19"), 2.4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
    p.setPen(pen)
    p.drawLine(6, 7, 18, 17)
    p.drawLine(6, 17, 18, 7)
    p.drawLine(6, 7, 13, 7)
    p.drawLine(6, 17, 13, 17)
    p.end()
    return QIcon(pm)


class ScreenSnipOverlay(QWidget):
    """Full-desktop snipping overlay: drag-select any QR code or image on PC -> shoot straight to iPhone Photos."""

    captured = Signal(str)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(
            None,
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool,
        )
        self.setCursor(Qt.CrossCursor)
        self.setAttribute(Qt.WA_DeleteOnClose, False)
        self._bg: QPixmap | None = None
        self._vrect = QRect()
        self._origin: QPoint | None = None
        self._current: QPoint | None = None

    def start_snip(self):
        screen = QGuiApplication.primaryScreen()
        if not screen:
            return
        self._vrect = screen.virtualGeometry()
        self._bg = screen.grabWindow(
            0, self._vrect.x(), self._vrect.y(), self._vrect.width(), self._vrect.height()
        )
        self._origin = None
        self._current = None
        self.setGeometry(self._vrect)
        self.show()
        self.raise_()
        self.activateWindow()

    def _selection_rect(self) -> QRect:
        if self._origin is None or self._current is None:
            return QRect()
        return QRect(self._origin, self._current).normalized()

    def paintEvent(self, event):
        if self._bg is None:
            return
        p = QPainter(self)
        p.drawPixmap(0, 0, self._bg)
        p.fillRect(self.rect(), QColor(0, 0, 0, 115))

        sel = self._selection_rect()
        if sel.width() > 2 and sel.height() > 2:
            dpr = self._bg.devicePixelRatio() or 1.0
            src = QRect(
                int(round(sel.x() * dpr)),
                int(round(sel.y() * dpr)),
                int(round(sel.width() * dpr)),
                int(round(sel.height() * dpr)),
            )
            p.drawPixmap(sel, self._bg, src)
            p.setPen(QPen(QColor("#10b981"), 2))
            p.drawRect(sel)
            # Compact dimension label
            dim_txt = f"{sel.width()} × {sel.height()}"
            tx = sel.x()
            ty = sel.y() - 22 if sel.y() > 28 else sel.bottom() + 6
            p.fillRect(tx, ty, 82, 18, QColor(15, 23, 42, 220))
            p.setPen(QColor("#34d399"))
            p.drawText(tx + 6, ty + 13, dim_txt)

        # Floating top hint banner
        hint = "Kéo khoanh vùng QR / Ảnh để bắn thẳng vào Album Ảnh iPhone   •   ESC hoặc chuột phải để hủy"
        fm = p.fontMetrics()
        bw = fm.horizontalAdvance(hint) + 28
        bx = (self.width() - bw) // 2
        p.fillRect(bx, 18, bw, 28, QColor(15, 23, 42, 225))
        p.setPen(QPen(QColor("#10b981"), 1))
        p.drawRect(bx, 18, bw, 28)
        p.setPen(QColor("#f1f5f9"))
        p.drawText(bx + 14, 36, hint)
        p.end()

    def mousePressEvent(self, event):
        if event.button() == Qt.RightButton:
            self.hide()
            return
        if event.button() == Qt.LeftButton:
            self._origin = event.position().toPoint()
            self._current = self._origin
            self.update()

    def mouseMoveEvent(self, event):
        if self._origin is not None:
            self._current = event.position().toPoint()
            self.update()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.LeftButton or self._origin is None or self._bg is None:
            return
        sel = self._selection_rect()
        self.hide()
        if sel.width() < 10 or sel.height() < 10:
            return
        dpr = self._bg.devicePixelRatio() or 1.0
        src = QRect(
            int(round(sel.x() * dpr)),
            int(round(sel.y() * dpr)),
            int(round(sel.width() * dpr)),
            int(round(sel.height() * dpr)),
        )
        cropped = self._bg.copy(src)
        tmp_path = os.path.join(
            tempfile.gettempdir(), f"fakeRemote_qr_{int(time.time() * 1000)}.png"
        )
        if cropped.save(tmp_path, "PNG"):
            self.captured.emit(tmp_path)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.hide()
            return
        super().keyPressEvent(event)


# ---------------------------------------------------------------------------
# UI Components
# ---------------------------------------------------------------------------

class DropOverlay(QWidget):
    """Top-level frameless translucent overlay that floats ABOVE native TightVNC HWND during file drags."""

    files_dropped = Signal(list)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(
            parent,
            Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.WindowDoesNotAcceptFocus,
        )
        self.setAcceptDrops(True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        box = QWidget(self)
        box.setObjectName("DropBox")
        box.setStyleSheet(
            """
            #DropBox {
                background-color: rgba(13, 17, 23, 215);
                border: 3px dashed #3fb950;
                border-radius: 12px;
            }
            """
        )
        bl = QVBoxLayout(box)
        lbl = QLabel("Thả Ảnh / Video / File vào đây\nTự động gửi qua USB vào Album Ảnh iPhone")
        lbl.setAlignment(Qt.AlignCenter)
        lbl.setStyleSheet("color: #3fb950; font-size: 16px; font-weight: 700; background: transparent; border: none;")
        bl.addWidget(lbl)
        layout.addWidget(box)
        self.hide()

    def show_over(self, global_rect: QRect):
        self.setGeometry(global_rect)
        if not self.isVisible():
            self.show()
            self.raise_()

    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dragLeaveEvent(self, event):
        self.hide()

    def dropEvent(self, event: QDropEvent):
        self.hide()
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            self.files_dropped.emit(paths)


UPDATE_RELEASE_API = "https://api.github.com/repos/DungAnh1301/TrollVNC-Plus/releases/latest"
UPDATE_STAMP_FILE = ".update_stamp.json"


class AutoUpdateWorker(QThread):
    """Silent GitHub Release (Latest) auto-updater for frozen Windows fakeRemote.exe."""

    progress_signal = Signal(int)
    status_signal = Signal(str)
    ready_to_apply = Signal(str, str)  # (bat_path, stage_root)
    finished_info = Signal(bool, str)  # (ok, message)

    def __init__(self, manual: bool = False, parent=None):
        super().__init__(parent)
        self.manual = manual

    def run(self):
        frozen = bool(getattr(sys, "frozen", False))
        if not frozen and not self.manual:
            return
        app_dir = Path(sys.executable).resolve().parent if frozen else Path(__file__).resolve().parent
        stamp_path = app_dir / UPDATE_STAMP_FILE

        try:
            r = _diagnostic_get(
                UPDATE_RELEASE_API,
                headers={"User-Agent": "fakeRemote-Updater", "Accept": "application/vnd.github+json"},
                timeout=6,
            )
            if r.status_code != 200:
                if self.manual:
                    self.finished_info.emit(False, f"Không kiểm tra được cập nhật (HTTP {r.status_code})")
                return
            rel = r.json()
            tag_name = str(rel.get("tag_name") or "")
            assets = rel.get("assets") or []
            target_asset = None
            for a in assets:
                aname = str(a.get("name") or "")
                if aname.startswith("fakeRemote_Windows") and aname.endswith(".zip"):
                    target_asset = a
                    break
            if not target_asset:
                if self.manual:
                    self.finished_info.emit(False, "Không tìm thấy gói Windows (.zip) trên bản Latest")
                return

            remote_updated = str(target_asset.get("updated_at") or "")
            remote_size = int(target_asset.get("size") or 0)
            dl_url = str(target_asset.get("browser_download_url") or "")
            if not dl_url or not remote_updated:
                return

            # 1. Exact stamp check (zero update-loop guarantee)
            if stamp_path.is_file():
                try:
                    st = json.loads(stamp_path.read_text(encoding="utf-8"))
                    if (
                        st.get("tag") == tag_name
                        and st.get("updated_at") == remote_updated
                        and int(st.get("size", 0)) == remote_size
                    ):
                        if self.manual:
                            self.finished_info.emit(True, f"Bạn đang dùng bản fakeRemote mới nhất ({tag_name})!")
                        return
                except Exception:
                    pass
            elif frozen:
                # First run of a freshly downloaded manual zip: compare remote updated_at vs local exe mtime
                try:
                    remote_ts = datetime.fromisoformat(remote_updated.replace("Z", "+00:00")).timestamp()
                    exe_mtime = os.path.getmtime(sys.executable)
                    if remote_ts <= exe_mtime + 180:
                        try:
                            stamp_path.write_text(
                                json.dumps({"tag": tag_name, "updated_at": remote_updated, "size": remote_size}),
                                encoding="utf-8",
                            )
                        except OSError:
                            pass
                        if self.manual:
                            self.finished_info.emit(True, f"Bạn đang dùng bản fakeRemote mới nhất ({tag_name})!")
                        return
                except Exception:
                    pass

            if not frozen:
                self.finished_info.emit(True, f"Bản Latest trên GitHub: {tag_name} ({remote_updated[:19].replace('T', ' ')} UTC) — chế độ dev bỏ qua ghi đè.")
                return

            # 2. Download zip into temp staging folder
            self.status_signal.emit(f"Có bản mới {tag_name} — đang tải cập nhật...")
            upd_root = Path(tempfile.gettempdir()) / "fakeRemote_auto_update"
            try:
                if upd_root.exists():
                    shutil.rmtree(upd_root, ignore_errors=True)
                upd_root.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                if self.manual:
                    self.finished_info.emit(False, f"Không tạo được thư mục tạm: {e}")
                return

            zip_file = upd_root / "update.zip"
            got = 0
            with _diagnostic_get(dl_url, stream=True, timeout=(10, 180), headers={"User-Agent": "fakeRemote-Updater"}) as dr:
                dr.raise_for_status()
                total = int(dr.headers.get("Content-Length") or remote_size or 0)
                with open(zip_file, "wb") as f:
                    for chunk in dr.iter_content(chunk_size=262144):
                        if chunk:
                            f.write(chunk)
                            got += len(chunk)
                            if total > 0:
                                self.progress_signal.emit(min(99, int(got * 100 / total)))

            if remote_size > 0 and got < remote_size:
                if self.manual:
                    self.finished_info.emit(False, "Tải cập nhật chưa đủ dung lượng — đã hủy an toàn.")
                return

            # 3. Extract and verify integrity (fakeRemote.exe + _internal)
            self.status_signal.emit("Đang giải nén bản cập nhật...")
            stage_dir = upd_root / "stage"
            with zipfile.ZipFile(zip_file, "r") as zf:
                zf.extractall(stage_dir)

            stage_root = stage_dir / "fakeRemote"
            if not (stage_root / "fakeRemote.exe").is_file():
                stage_root = stage_dir
            if not (stage_root / "fakeRemote.exe").is_file() or not (stage_root / "_internal").is_dir():
                if self.manual:
                    self.finished_info.emit(False, "Gói zip không hợp lệ — đã hủy an toàn.")
                return

            # Write update stamp into staged folder so the relaunched app knows it is up to date
            (stage_root / UPDATE_STAMP_FILE).write_text(
                json.dumps({"tag": tag_name, "updated_at": remote_updated, "size": remote_size}, indent=2),
                encoding="utf-8",
            )

            # 4. Generate silent Windows updater batch script (wait for PID -> robocopy -> relaunch -> cleanup)
            bat_path = upd_root / "apply_update.bat"
            bat_content = (
                "@echo off\r\n"
                "setlocal\r\n"
                "set \"PID=%~1\"\r\n"
                "set \"SRC=%~2\"\r\n"
                "set \"DST=%~3\"\r\n"
                "set \"EXE=%~4\"\r\n"
                "set /a TRIES=0\r\n"
                ":waitloop\r\n"
                "tasklist /FI \"PID eq %PID%\" 2>NUL | find /I \"%PID%\" >NUL\r\n"
                "if not errorlevel 1 (\r\n"
                "    set /a TRIES+=1\r\n"
                "    if %TRIES% GEQ 15 goto forcekill\r\n"
                "    ping -n 2 127.0.0.1 >NUL\r\n"
                "    goto waitloop\r\n"
                ")\r\n"
                "goto docopy\r\n"
                ":forcekill\r\n"
                "taskkill /PID %PID% /F >NUL 2>&1\r\n"
                "ping -n 2 127.0.0.1 >NUL\r\n"
                ":docopy\r\n"
                "ping -n 2 127.0.0.1 >NUL\r\n"
                "robocopy \"%SRC%\" \"%DST%\" /E /R:5 /W:1 /NFL /NDL /NJH /NJS /NC /NS /NP >NUL\r\n"
                "start \"\" /D \"%DST%\" \"%EXE%\"\r\n"
                "ping -n 3 127.0.0.1 >NUL\r\n"
                "rmdir /S /Q \"%~dp0\" >NUL 2>&1\r\n"
            )
            bat_path.write_text(bat_content, encoding="utf-8")
            self.progress_signal.emit(100)
            self.ready_to_apply.emit(str(bat_path), str(stage_root))
        except Exception as e:
            diag_exception("updater.failed", e, manual=self.manual)
            if self.manual:
                self.finished_info.emit(False, f"Lỗi kiểm tra cập nhật: {e}")


class SetupDialog(QDialog):
    """Compact popup dialog for Album, FFmpeg, Ports, and iPhone Photos/Files browser."""

    def __init__(self, parent: "FakeRemoteViewer"):
        super().__init__(parent)
        self.viewer = parent
        self.setWindowTitle(f"Cài đặt fakeRemote v{WINDOWS_VERSION} & Trình duyệt iPhone")
        self.resize(560, 640)
        self.setStyleSheet(parent.styleSheet())

        root = QVBoxLayout(self)
        tabs = QTabWidget()

        cfg_tab = QWidget()
        cfg = QVBoxLayout(cfg_tab)

        r1 = QHBoxLayout()
        r1.addWidget(QLabel("Đích lưu:"))
        self.target_combo = QComboBox()
        self.target_combo.addItem("Tự động (Ảnh/Video -> Album Ảnh, khác -> Tệp)", "auto")
        self.target_combo.addItem("Bắt buộc vào Album Ảnh (Photos)", "photos")
        self.target_combo.addItem("Lưu vào thư mục Tệp (Downloads/TrollVNC)", "files")
        idx = self.target_combo.findData(parent.upload_target)
        if idx >= 0:
            self.target_combo.setCurrentIndex(idx)
        r1.addWidget(self.target_combo, 1)
        cfg.addLayout(r1)

        r2 = QHBoxLayout()
        r2.addWidget(QLabel("Tên Album Ảnh:"))
        self.album_combo = QComboBox()
        self.album_combo.setEditable(True)
        self.album_combo.addItem("")
        self.album_combo.addItem("PC Transfers")
        for a in parent.cached_albums:
            if a not in ("", "PC Transfers"):
                self.album_combo.addItem(a)
        self.album_combo.setCurrentText(parent.upload_album)
        r2.addWidget(self.album_combo, 1)
        cfg.addLayout(r2)

        self.ffmpeg_chk = QCheckBox("Tự động chuyển video không chuẩn (.mkv/.avi/.webm) bằng FFmpeg")
        self.ffmpeg_chk.setChecked(parent.auto_convert_video)
        cfg.addWidget(self.ffmpeg_chk)

        r_q = QHBoxLayout()
        r_q.addWidget(QLabel("Chất lượng hình ảnh (H.264):"))
        self.quality_combo = QComboBox()
        self.quality_combo.addItem("SD — Siêu nhẹ (3 Mbps · Wi-Fi yếu / nhiều máy)", 3000)
        self.quality_combo.addItem("HD — Mượt gọn (6 Mbps · Wi-Fi 5 GHz)", 6000)
        self.quality_combo.addItem("Full HD — Sắc nét (12 Mbps · Khuyên dùng)", 12000)
        self.quality_combo.addItem("Ultra HD — Siêu nét (20 Mbps · Chuyên USB)", 20000)
        q_idx = self.quality_combo.findData(parent.h264_bitrate_kbps)
        if q_idx >= 0:
            self.quality_combo.setCurrentIndex(q_idx)
        r_q.addWidget(self.quality_combo, 1)
        cfg.addLayout(r_q)

        r_fps = QHBoxLayout()
        r_fps.addWidget(QLabel("Giới hạn FPS tối đa:"))
        self.fps_combo = QComboBox()
        self.fps_combo.addItem("Không giới hạn (mượt tối đa, 50–60 FPS)", 0)
        self.fps_combo.addItem("45 FPS (mượt cao, giảm nhẹ tải iPhone)", 45)
        self.fps_combo.addItem("30 FPS (khuyên dùng — mượt & mát máy SE3)", 30)
        self.fps_combo.addItem("24 FPS (nhẹ máy, treo lâu nhiều giờ)", 24)
        self.fps_combo.addItem("15 FPS (siêu tiết kiệm pin & nhiệt iPhone)", 15)
        f_idx = self.fps_combo.findData(parent.max_fps)
        if f_idx >= 0:
            self.fps_combo.setCurrentIndex(f_idx)
        r_fps.addWidget(self.fps_combo, 1)
        cfg.addLayout(r_fps)

        # --- CapCut Auto-Send Section ---
        sep = QFrame()
        sep.setFrameShape(QFrame.HLine)
        sep.setStyleSheet("color: #1f2937; margin: 4px 0;")
        cfg.addWidget(sep)

        cap_title = QLabel("🎬 Tự động bắn video từ CapCut sang iPhone")
        cap_title.setStyleSheet("color: #34d399; font-weight: 700; font-size: 12px;")
        cfg.addWidget(cap_title)

        self.capcut_chk = QCheckBox("Bật tự động gửi ngay khi CapCut xuất xong video mới")
        self.capcut_chk.setChecked(parent.capcut_auto_send)
        cfg.addWidget(self.capcut_chk)

        r_cap = QHBoxLayout()
        r_cap.addWidget(QLabel("Thư mục xuất:"))
        self.capcut_dir_edit = QLineEdit(parent.capcut_watch_dir)
        self.capcut_dir_edit.setPlaceholderText("Chọn hoặc quét thư mục CapCut xuất video")
        r_cap.addWidget(self.capcut_dir_edit, 1)
        scan_cap_btn = QPushButton("Quét CapCut")
        scan_cap_btn.setToolTip("Tự động đọc thư mục xuất video hiện tại từ cấu hình CapCut Desktop")
        scan_cap_btn.clicked.connect(self._scan_capcut_dir)
        r_cap.addWidget(scan_cap_btn)
        browse_cap_btn = QPushButton("Chọn...")
        browse_cap_btn.clicked.connect(self._browse_capcut_dir)
        r_cap.addWidget(browse_cap_btn)
        cfg.addLayout(r_cap)

        self.capcut_scan_lbl = QLabel("")
        self.capcut_scan_lbl.setStyleSheet("color: #22c55e; font-size: 11px;")
        self.capcut_scan_lbl.hide()
        cfg.addWidget(self.capcut_scan_lbl)

        self.capcut_sub_chk = QCheckBox("Quét cả thư mục con (khi CapCut tự tạo thư mục theo tên project)")
        self.capcut_sub_chk.setChecked(parent.capcut_include_subfolders)
        cfg.addWidget(self.capcut_sub_chk)

        self.capcut_del_chk = QCheckBox("Tự xóa video trên PC sau khi bắn thành công sang iPhone")
        self.capcut_del_chk.setChecked(parent.capcut_delete_after_send)
        cfg.addWidget(self.capcut_del_chk)

        sep2 = QFrame()
        sep2.setFrameShape(QFrame.HLine)
        sep2.setStyleSheet("color: #1f2937; margin: 4px 0;")
        cfg.addWidget(sep2)

        hk_title = QLabel("⌨ Phím tắt toàn cục (hỗ trợ 1 phím F1–F12 hoặc tổ hợp phím)")
        hk_title.setStyleSheet("color: #38bdf8; font-weight: 700; font-size: 12px;")
        cfg.addWidget(hk_title)

        def _make_hk_row(label_text: str, current_seq: str) -> QKeySequenceEdit:
            row = QHBoxLayout()
            lbl = QLabel(label_text)
            lbl.setMinimumWidth(210)
            row.addWidget(lbl)
            ed = QKeySequenceEdit(QKeySequence(current_seq))
            if hasattr(ed, "setMaximumSequenceLength"):
                ed.setMaximumSequenceLength(1)
            row.addWidget(ed, 1)
            clr = QToolButton()
            clr.setText("✕")
            clr.setToolTip("Xóa phím tắt này")
            clr.clicked.connect(ed.clear)
            row.addWidget(clr)
            cfg.addLayout(row)
            return ed

        self.hk_qr_edit = _make_hk_row("Chụp QR / Ảnh gửi sang iPhone:", parent.hotkey_qr)
        self.hk_capcut_edit = _make_hk_row("Bật / Tắt CapCut Auto-Send:", parent.hotkey_capcut)
        self.hk_shot_edit = _make_hk_row("Chụp màn hình iPhone → PC:", parent.hotkey_shot)

        sep3 = QFrame()
        sep3.setFrameShape(QFrame.HLine)
        sep3.setStyleSheet("color: #1f2937; margin: 4px 0;")
        cfg.addWidget(sep3)

        r3 = QHBoxLayout()
        r3.addWidget(QLabel("Port VNC:"))
        self.vnc_port_edit = QLineEdit(str(parent.vnc_port))
        self.vnc_port_edit.setFixedWidth(70)
        r3.addWidget(self.vnc_port_edit)
        r3.addWidget(QLabel("Port Media:"))
        self.media_port_edit = QLineEdit(str(parent.media_port))
        self.media_port_edit.setFixedWidth(70)
        r3.addWidget(self.media_port_edit)
        r3.addStretch()
        cfg.addLayout(r3)

        r_upd = QHBoxLayout()
        self.auto_update_chk = QCheckBox("Tự động cập nhật bản mới khi mở app")
        self.auto_update_chk.setChecked(parent.auto_update)
        r_upd.addWidget(self.auto_update_chk, 1)
        chk_upd_btn = QPushButton("Kiểm tra cập nhật")
        chk_upd_btn.clicked.connect(self._check_update_now)
        r_upd.addWidget(chk_upd_btn)
        cfg.addLayout(r_upd)

        r_wheel = QHBoxLayout()
        r_wheel.addWidget(QLabel("Độ nhạy cuộn chuột:"))
        self.wheel_sens_combo = QComboBox()
        for lbl, val in (
            ("Rất nhẹ (50%)", 0.5),
            ("Nhẹ (75%)", 0.75),
            ("Vừa (100% — Mặc định)", 1.0),
            ("Nhanh (140%)", 1.4),
            ("Rất nhanh (180%)", 1.8),
        ):
            self.wheel_sens_combo.addItem(lbl, val)
        ws_idx = self.wheel_sens_combo.findData(parent.wheel_sensitivity)
        if ws_idx < 0:
            ws_idx = 2
        self.wheel_sens_combo.setCurrentIndex(ws_idx)
        r_wheel.addWidget(self.wheel_sens_combo, 1)
        cfg.addLayout(r_wheel)

        self.direct_paste_chk = QCheckBox("Tắt hỏi Allow Paste khi Ctrl+V (gõ thẳng — chỉ bật cho máy bị hỏi Allow)")
        self.direct_paste_chk.setChecked(parent.direct_type_paste)
        cfg.addWidget(self.direct_paste_chk)

        save_btn = QPushButton("Lưu cài đặt")
        save_btn.setObjectName("PrimaryBtn")
        save_btn.clicked.connect(self._save_settings)
        cfg.addWidget(save_btn)

        cfg.addWidget(QLabel("Nhật ký truyền:"))
        self.log_view = QTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setPlainText("\n".join(parent.logs[-80:]))
        cfg.addWidget(self.log_view, 1)
        tabs.addTab(cfg_tab, "Cài đặt & Nhật ký")

        if DIAGNOSTICS_ACTIVE:
            diagnostics_tab = QWidget()
            diagnostics_layout = QVBoxLayout(diagnostics_tab)
            diagnostics_help = QLabel(
                "Log chi tiết đang được ghi tự động.\n"
                "Khi đổi VPN hoặc bị đứng, bấm nút đánh dấu tương ứng.\n"
                "Sau đó kết nối lại như bình thường và xuất ZIP để gửi chẩn đoán."
            )
            diagnostics_help.setWordWrap(True)
            diagnostics_layout.addWidget(diagnostics_help)
            mark_vpn_btn = QPushButton("Đánh dấu: vừa đổi VPN")
            mark_vpn_btn.clicked.connect(lambda: parent.mark_diagnostic("vpn_switch"))
            diagnostics_layout.addWidget(mark_vpn_btn)
            mark_stall_btn = QPushButton("Đánh dấu: mất kết nối / đứng hình")
            mark_stall_btn.clicked.connect(lambda: parent.mark_diagnostic("connection_stalled"))
            diagnostics_layout.addWidget(mark_stall_btn)
            export_log_btn = QPushButton("Xuất log chẩn đoán (.zip)")
            export_log_btn.clicked.connect(parent.export_diagnostic_logs)
            diagnostics_layout.addWidget(export_log_btn)
            open_log_btn = QPushButton("Mở thư mục log")
            open_log_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(get_log_dir())))
            diagnostics_layout.addWidget(open_log_btn)
            log_path_label = QLabel(get_log_dir())
            log_path_label.setWordWrap(True)
            log_path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            diagnostics_layout.addWidget(log_path_label)
            diagnostics_layout.addStretch()
            tabs.addTab(diagnostics_tab, "Chẩn đoán kết nối")

        p_tab = QWidget()
        pl = QVBoxLayout(p_tab)
        pb = QHBoxLayout()
        ref_p = QPushButton("Tải lại Ảnh/Video")
        ref_p.clicked.connect(self._load_photos)
        dl_p = QPushButton("Tải về PC")
        dl_p.setObjectName("AccentBtn")
        dl_p.clicked.connect(self._download_photo)
        pb.addWidget(ref_p)
        pb.addWidget(dl_p)
        pb.addStretch()
        pl.addLayout(pb)
        self.photos_tbl = QTableWidget(0, 3)
        self.photos_tbl.setHorizontalHeaderLabels(["Tên", "Loại", "Kích thước"])
        self.photos_tbl.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.photos_tbl.setSelectionBehavior(QTableWidget.SelectRows)
        self.photos_tbl.setEditTriggers(QTableWidget.NoEditTriggers)
        pl.addWidget(self.photos_tbl)
        tabs.addTab(p_tab, "Ảnh trên iPhone")

        f_tab = QWidget()
        fl = QVBoxLayout(f_tab)
        fb = QHBoxLayout()
        ref_f = QPushButton("Tải lại Tệp")
        ref_f.clicked.connect(self._load_files)
        dl_f = QPushButton("Tải về PC")
        dl_f.setObjectName("AccentBtn")
        dl_f.clicked.connect(self._download_file)
        fb.addWidget(ref_f)
        fb.addWidget(dl_f)
        fb.addStretch()
        fl.addLayout(fb)
        self.files_tbl = QTableWidget(0, 2)
        self.files_tbl.setHorizontalHeaderLabels(["Tên tệp", "Dung lượng"])
        self.files_tbl.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.files_tbl.setSelectionBehavior(QTableWidget.SelectRows)
        self.files_tbl.setEditTriggers(QTableWidget.NoEditTriggers)
        fl.addWidget(self.files_tbl)
        tabs.addTab(f_tab, "Tệp trên iPhone")

        root.addWidget(tabs)

        def load_browser_tab(index):
            if tabs.widget(index) is p_tab:
                self._load_photos()
            elif tabs.widget(index) is f_tab:
                self._load_files()

        # Keep diagnostics/export available immediately when the phone API is down.
        tabs.currentChanged.connect(load_browser_tab)

    def _scan_capcut_dir(self):
        detected, label = _detect_capcut_export_dir()
        if detected:
            self.capcut_dir_edit.setText(detected)
            self.capcut_scan_lbl.setStyleSheet("color: #22c55e; font-size: 11px;")
            self.capcut_scan_lbl.setText(f"✓ Đã quét thấy thư mục xuất của {label}: {detected}")
            self.capcut_scan_lbl.show()
        else:
            self.capcut_scan_lbl.setStyleSheet("color: #f59e0b; font-size: 11px;")
            self.capcut_scan_lbl.setText("Không tìm thấy cấu hình xuất của CapCut trên máy — hãy bấm 'Chọn...' thủ công.")
            self.capcut_scan_lbl.show()

    def _browse_capcut_dir(self):
        start_dir = self.capcut_dir_edit.text().strip() or _default_capcut_dir()
        picked = QFileDialog.getExistingDirectory(self, "Chọn thư mục CapCut xuất video", start_dir)
        if picked:
            self.capcut_dir_edit.setText(picked)
            self.capcut_scan_lbl.hide()

    def _check_update_now(self):
        self.viewer.start_auto_update(manual=True)
        self.accept()

    def _save_settings(self):
        self.viewer.upload_target = self.target_combo.currentData()
        self.viewer.upload_album = self.album_combo.currentText().strip()
        self.viewer.auto_convert_video = self.ffmpeg_chk.isChecked()
        self.viewer.auto_update = self.auto_update_chk.isChecked()
        self.viewer.direct_type_paste = self.direct_paste_chk.isChecked()
        self.viewer.wheel_sensitivity = float(self.wheel_sens_combo.currentData() or 1.0)
        self.viewer.viewport.set_wheel_sensitivity(self.viewer.wheel_sensitivity)
        self.viewer.h264_bitrate_kbps = int(self.quality_combo.currentData() or 12000)
        self.viewer.viewport.set_h264_bitrate(self.viewer.h264_bitrate_kbps)
        self.viewer.max_fps = int(self.fps_combo.currentData() or 0)
        self.viewer.viewport.set_max_fps(self.viewer.max_fps)
        self.viewer.vnc_port = int(self.vnc_port_edit.text().strip() or "5901")
        self.viewer.media_port = int(self.media_port_edit.text().strip() or "5910")
        self.viewer.capcut_watch_dir = self.capcut_dir_edit.text().strip() or _default_capcut_dir()
        self.viewer.capcut_include_subfolders = self.capcut_sub_chk.isChecked()
        self.viewer.capcut_delete_after_send = self.capcut_del_chk.isChecked()
        self.viewer.hotkey_qr = self.hk_qr_edit.keySequence().toString(QKeySequence.PortableText)
        self.viewer.hotkey_capcut = self.hk_capcut_edit.keySequence().toString(QKeySequence.PortableText)
        self.viewer.hotkey_shot = self.hk_shot_edit.keySequence().toString(QKeySequence.PortableText)
        self.viewer.set_capcut_auto_send(self.capcut_chk.isChecked(), save=False)
        self.viewer._save_config()
        self.viewer.add_log(
            f"[Setup] Đích={self.viewer.upload_target} | Album='{self.viewer.upload_album}' | "
            f"H264={self.viewer.h264_bitrate_kbps // 1000}Mbps | "
            f"CapCut={'BẬT' if self.viewer.capcut_auto_send else 'TẮT'} ({self.viewer.capcut_watch_dir})"
        )
        self.accept()

    def _load_photos(self):
        try:
            r = _diagnostic_get(f"{self.viewer.media_base_url()}/api/photos?limit=50", timeout=5)
            items = r.json().get("photos", [])
            self.photos_tbl.setRowCount(len(items))
            for row, it in enumerate(items):
                cell = QTableWidgetItem(it.get("filename", ""))
                cell.setData(Qt.UserRole, it.get("id", ""))
                self.photos_tbl.setItem(row, 0, cell)
                self.photos_tbl.setItem(row, 1, QTableWidgetItem(it.get("type", "")))
                self.photos_tbl.setItem(row, 2, QTableWidgetItem(f"{it.get('width', 0)}x{it.get('height', 0)}"))
        except Exception as exc:
            diag_exception("browser.photos_failed", exc)

    def _load_files(self):
        try:
            r = _diagnostic_get(f"{self.viewer.media_base_url()}/api/files", timeout=5)
            items = r.json().get("files", [])
            self.files_tbl.setRowCount(len(items))
            for row, it in enumerate(items):
                self.files_tbl.setItem(row, 0, QTableWidgetItem(it.get("name", "")))
                self.files_tbl.setItem(row, 1, QTableWidgetItem(format_bytes(int(it.get("size", 0)))))
        except Exception as exc:
            diag_exception("browser.files_failed", exc)

    def _download_photo(self):
        row = self.photos_tbl.currentRow()
        if row < 0:
            return
        item = self.photos_tbl.item(row, 0)
        dest, _ = QFileDialog.getSaveFileName(self, "Lưu Ảnh/Video", item.text())
        if dest:
            url = f"{self.viewer.media_base_url()}/api/photo_download?{urllib.parse.urlencode({'id': item.data(Qt.UserRole)})}"
            self.viewer.start_download(url, dest)

    def _download_file(self):
        row = self.files_tbl.currentRow()
        if row < 0:
            return
        name = self.files_tbl.item(row, 0).text()
        dest, _ = QFileDialog.getSaveFileName(self, "Lưu Tệp", name)
        if dest:
            url = f"{self.viewer.media_base_url()}/api/download?{urllib.parse.urlencode({'name': name})}"
            self.viewer.start_download(url, dest)


_SYSLOG_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_SYSLOG_FILTER_RE = re.compile(
    r"XoaInfo|FakeInfoCore|paths-deny",
    re.IGNORECASE,
)
_SYSLOG_BUNDLE_RE = re.compile(r"bundleIdentifier init:\s*([^\s,;]+)", re.IGNORECASE)


class SyslogFakeWatcher(QThread):
    """Out-of-process iOS syslog watcher via USB (pymobiledevice3) — zero footprint on target app."""

    log_line = Signal(str)
    status_badge = Signal(str, str)  # (text, hex_color)

    def __init__(self, udid: str | None = None, parent=None):
        super().__init__(parent)
        self.udid = (udid or "").strip()
        self._stop_evt = threading.Event()
        self._proc: subprocess.Popen | None = None

    def stop(self):
        self._stop_evt.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def run(self):
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8:replace"

        cmd = ["pymobiledevice3", "syslog", "live"]
        if self.udid:
            cmd.extend(["--udid", self.udid])

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=env,
                creationflags=creationflags,
            )
        except FileNotFoundError:
            self.status_badge.emit("NO pymobiledevice3", "#f59e0b")
            self.log_line.emit("[ERR] Không tìm thấy pymobiledevice3 trong PATH")
            return
        except Exception as exc:
            self.status_badge.emit("LOG ERR", "#f85149")
            self.log_line.emit(f"[ERR] Không thể mở syslog: {exc}")
            return

        self.status_badge.emit("LOG: LIVE", "#38bdf8")
        try:
            assert self._proc.stdout is not None
            for raw_line in self._proc.stdout:
                if self._stop_evt.is_set():
                    break
                line = _SYSLOG_ANSI_RE.sub("", raw_line.decode("utf-8", errors="replace")).rstrip("\r\n")
                if not line or not _SYSLOG_FILTER_RE.search(line):
                    continue
                self.log_line.emit(line)
                low = line.lower()
                if "{xoainfo.dylib}" not in low:
                    continue
                m = _SYSLOG_BUNDLE_RE.search(line)
                if m:
                    short_bundle = m.group(1).split(".")[-1][:18]
                    self.status_badge.emit(f"FAKE: {short_bundle}", "#38bdf8")
                elif "done init" in low:
                    self.status_badge.emit("FAKE OK", "#3fb950")
                elif "error" in low or "missing" in low or "fail" in low:
                    self.status_badge.emit("FAKE ERR", "#f85149")
        except Exception as exc:
            if not self._stop_evt.is_set():
                self.log_line.emit(f"[ERR] Luồng syslog dừng: {exc}")
        finally:
            self.stop()
            if not self._stop_evt.is_set():
                self.status_badge.emit("LOG: OFF", "#64748b")


class SyslogPopupDialog(QDialog):
    """Compact live viewer for filtered USB syslog lines."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("fakeRemote — FakeInfo USB Syslog")
        self.resize(680, 400)
        self._all_lines: list[str] = []
        self._max_lines = 500

        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        top = QHBoxLayout()
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("Lọc nhanh (vd: TikTok, SpeedTest, XoaInfo, Model...)")
        self.filter_edit.textChanged.connect(self._refresh_view)
        top.addWidget(self.filter_edit, 1)

        clear_btn = QPushButton("Xóa")
        clear_btn.clicked.connect(self.clear_logs)
        top.addWidget(clear_btn)
        lay.addLayout(top)

        self.text = QTextEdit()
        self.text.setReadOnly(True)
        self.text.setStyleSheet(
            "background-color: #090d16; color: #cbd5e1; "
            "font-family: Consolas, monospace; font-size: 11px;"
        )
        lay.addWidget(self.text, 1)

    def append_line(self, line: str):
        self._all_lines.append(line)
        if len(self._all_lines) > self._max_lines:
            self._all_lines = self._all_lines[-self._max_lines:]
        flt = self.filter_edit.text().strip().lower()
        if not flt or flt in line.lower():
            self.text.append(line)

    def clear_logs(self):
        self._all_lines.clear()
        self.text.clear()

    def _refresh_view(self):
        flt = self.filter_edit.text().strip().lower()
        if not flt:
            self.text.setPlainText("\n".join(self._all_lines))
        else:
            self.text.setPlainText("\n".join(l for l in self._all_lines if flt in l.lower()))


class FakeRemoteViewer(QMainWindow):
    """Single compact bezel-tight fakeRemote window: TightVNC + Full USB Keyboard + 2-Way Clipboard + Drag-Drop."""

    ios_clip_received = Signal(str)
    capcut_fs_changed = Signal()
    reconnect_checked = Signal(str, str, dict)
    rrs_updated = Signal(str, str, str)
    vpn_updated = Signal(str, str, str, bool)
    fake_info_updated = Signal(str, str, str)
    wake_scan_ready = Signal()
    vpn_recheck_ready = Signal()

    def __init__(self):
        super().__init__()
        self.setWindowTitle("fakeRemote")
        self._diagnostic_session = new_session_id("viewer")
        self._diagnostic_attempt = None
        self._diagnostic_last_tick = time.monotonic()
        self._diagnostic_vpn_state = None
        self._diagnostic_rrs_state = None
        diag("viewer.created", viewer=self._diagnostic_session, diagnostic_build=DIAGNOSTIC_BUILD)
        ico_path = (Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "fakeremote.ico")
        if not ico_path.is_file():
            ico_path = Path(__file__).resolve().parent / "fakeremote.ico"
        if ico_path.is_file():
            self.setWindowIcon(QIcon(str(ico_path)))
        self.resize(450, 860)
        self.setAcceptDrops(True)

        self.vnc_port = 5901
        self.media_port = 5910
        self.usb_jpeg_quality = 7
        self.h264_bitrate_kbps = 12000
        self.max_fps = 0
        self.upload_target = "auto"
        self.upload_album = "PC Transfers"
        self.auto_convert_video = find_ffmpeg() is not None
        self.auto_update = True
        self.direct_type_paste = False
        self.wheel_sensitivity = 1.0
        self._update_worker: AutoUpdateWorker | None = None
        self.capcut_auto_send = False
        self.capcut_watch_dir = _default_capcut_dir()
        self.capcut_include_subfolders = True
        self.capcut_delete_after_send = False
        self.hotkey_qr = "F8"
        self.hotkey_capcut = "F9"
        self.hotkey_shot = "F10"
        self._registered_hotkey_ids: set[int] = set()
        self.cached_albums: list[str] = []
        self.logs: list[str] = []

        self.usb_forwarders: dict[str, USBPortForwarder] = {}
        self.active_usb_device_id: int | None = None
        self.worker = None
        self.scan_worker = None
        self._syslog_watcher: SyslogFakeWatcher | None = None
        self._syslog_dialog: SyslogPopupDialog | None = None

        self._last_pushed_clip = ""
        self._last_ios_clip = ""
        self._clip_lock = threading.Lock()
        self._clip_push_gen = 0
        self._clip_push_inflight = 0
        self._clip_inflight_text = ""
        self._clip_inflight_done = threading.Event()
        self._clip_inflight_done.set()
        self._clip_session = _DiagnosticHTTPSession()
        self._last_pc_clip_ts = 0.0
        self._last_win_clip_seq = int(user32.GetClipboardSequenceNumber() or 0)
        self._last_seen_rrs_key = ""
        self._suppress_pc_clip_event = False
        self._clip_poll_busy = False
        self._rrs_poll_busy = False
        self._phone_aspect = 1170.0 / 2532.0
        self._top_chrome_h = 60
        self._temp_paste_files: set[str] = set()
        self._upload_queue: list[tuple[list[str], bool, str]] = []
        self._current_upload_delete_paths: list[str] = []
        self._current_upload_tag: str = ""
        self._capcut_watcher = CapCutFolderWatcher()
        self._conn_mode = "usb"  # "usb" or "wifi" — strictly locked, never auto-switches
        self._locked_device: dict | None = None
        self._reconnect_probe_id: str | None = None
        self._usb_missing_count = 0
        self._force_reconnect_on_scan = False
        self._closing = False
        self._saved_vp_h = 0
        self._saved_win_size: tuple[int, int] | None = None
        self._saved_win_pos: tuple[int, int] | None = None
        self._st_font_px: float = 10.5
        self._fps_color: str = "#64748b"
        self._vpn_color: str = "#64748b"
        self._rrs_color: str = "#64748b"
        self._fake_info_color: str = "#64748b"

        self._hi_res_timer = False
        if winmm is not None:
            try:
                if winmm.timeBeginPeriod(1) == 0:
                    self._hi_res_timer = True
            except Exception:
                pass
        self._load_config()
        diag("viewer.settings", viewer=self._diagnostic_session, mode=self._conn_mode,
             vnc_port=self.vnc_port, media_port=self.media_port, bitrate_kbps=self.h264_bitrate_kbps,
             max_fps=self.max_fps, capcut_auto_send=self.capcut_auto_send, auto_update=self.auto_update)
        self._apply_style()
        self._build_ui()

        # Restore previously saved window size & position (if valid on current monitors)
        self.setMinimumSize(260, 360)
        if self._saved_win_size is not None:
            sw, sh = self._saved_win_size
            self.resize(max(sw, 260), max(sh, 360))
        elif self._saved_vp_h > 0:
            self._snap_window_to_aspect(self._saved_vp_h)
        if self._saved_win_pos is not None:
            sx, sy = self._saved_win_pos
            screen = QGuiApplication.primaryScreen()
            if screen and screen.virtualGeometry().adjusted(-100, -40, 100, 100).contains(QPoint(sx + 60, sy + 40)):
                self.move(sx, sy)

        # Sync mode_combo with loaded config
        mode_idx = self.mode_combo.findData(self._conn_mode)
        if mode_idx >= 0:
            self.mode_combo.setCurrentIndex(mode_idx)

        # 2-way PC <-> iPhone UTF-8 clipboard sync (Win32 sequence watcher + delivery confirmation + pre-paste sync)
        self.ios_clip_received.connect(self._apply_ios_clipboard_to_pc)
        self.reconnect_checked.connect(self._on_reconnect_checked)
        QApplication.clipboard().dataChanged.connect(self._on_pc_clipboard_changed)
        self._win_clip_timer = QTimer(self)
        self._win_clip_timer.timeout.connect(self._check_win32_clipboard_seq)
        self._win_clip_timer.start(350)
        self._clip_pull_timer = QTimer(self)
        self._clip_pull_timer.timeout.connect(self._poll_ios_clipboard)
        self._clip_pull_timer.start(1500)

        # Auto-reconnect ONLY to the exact locked device (never jumps to another iPhone or Wi-Fi)
        self._reconnect_timer = QTimer(self)
        self._reconnect_timer.timeout.connect(self._check_auto_reconnect)
        self._reconnect_timer.start(2500)

        # Poll active FakeInfo RRS + VPN location from iPhone every 3s
        self.rrs_updated.connect(self._apply_rrs_label)
        self.vpn_updated.connect(self._apply_vpn_badge)
        self.fake_info_updated.connect(self._apply_fake_info_label)
        self.wake_scan_ready.connect(self.scan_devices)
        self.vpn_recheck_ready.connect(lambda: QTimer.singleShot(1600, self._poll_active_rrs))
        self._rrs_timer = QTimer(self)
        self._rrs_timer.timeout.connect(self._poll_active_rrs)
        self._rrs_timer.start(3000)

        # Live FPS & frame-size telemetry badge (1Hz, ~0% CPU)
        self._fps_timer = QTimer(self)
        self._fps_timer.timeout.connect(self._update_fps_badge)
        self._fps_timer.start(1000)

        self._diagnostic_timer = QTimer(self)
        self._diagnostic_timer.timeout.connect(self._diagnostic_tick)
        if DIAGNOSTICS_ACTIVE:
            self._diagnostic_timer.start(5000)

        # Event-driven CapCut watcher (0% CPU when idle; 1s timer runs ONLY while a video is actively rendering)
        self.capcut_fs_changed.connect(self._on_capcut_fs_changed)
        self._capcut_timer = QTimer(self)
        self._capcut_timer.timeout.connect(self._poll_capcut_folder)
        if self.capcut_auto_send:
            self.set_capcut_auto_send(True, save=False)
        else:
            self._update_capcut_btn()
        QTimer.singleShot(150, self._register_global_hotkeys)

        self._status_reset_timer = QTimer(self)
        self._status_reset_timer.setSingleShot(True)
        self._status_reset_timer.timeout.connect(self._reset_status_to_dot)

        # Silent auto-update check 4s after launch (only in frozen .exe when enabled)
        QTimer.singleShot(4000, lambda: self.start_auto_update(manual=False) if self.auto_update else None)

        self.scan_devices()

    def _diagnostic_state(self):
        return {
            "viewer": self._diagnostic_session,
            "attempt": self._diagnostic_attempt,
            "mode": self._conn_mode,
            "device": _diagnostic_device(self.current_device()),
            "locked_device": _diagnostic_device(self._locked_device),
            "active_usb_device_id": self.active_usb_device_id,
            "forwarders": {kind: {"local_port": fw.local_port, "device_id": fw.device_id}
                           for kind, fw in list(self.usb_forwarders.items())},
            "reconnect_busy": self._reconnect_probe_id is not None,
            "usb_missing_count": self._usb_missing_count,
            "force_reconnect_on_scan": self._force_reconnect_on_scan,
            "scan_running": bool(self.scan_worker and self.scan_worker.isRunning()),
            "transfer_running": bool(self.worker and self.worker.isRunning()),
            "upload_queue_batches": len(self._upload_queue),
            "temporary_files": len(self._temp_paste_files),
            "clipboard_poll_busy": self._clip_poll_busy,
            "clipboard_push_inflight": self._clip_push_inflight,
            "rrs_poll_busy": self._rrs_poll_busy,
            "visible": self.isVisible(), "minimized": self.isMinimized(),
            "closing": self._closing,
            "viewport": self.viewport.diagnostic_snapshot(),
        }

    def _record_diagnostic(self, event: str, **fields):
        if not DIAGNOSTICS_ACTIVE:
            return
        try:
            state = self._diagnostic_state()
            state.update(fields)
            diag(event, **state)
        except Exception as exc:
            diag_exception("viewer.event_snapshot_failed", exc, original_event=event)

    def _diagnostic_tick(self):
        try:
            now = time.monotonic()
            gap_ms = round((now - self._diagnostic_last_tick) * 1000, 1)
            self._diagnostic_last_tick = now
            diag("viewer.snapshot", ui_tick_gap_ms=gap_ms, **self._diagnostic_state())
            if gap_ms > 8000:
                diag("viewer.ui_timer_delayed", level="WARNING", gap_ms=gap_ms,
                     viewer=self._diagnostic_session)
        except Exception as exc:
            diag_exception("viewer.snapshot_failed", exc)

    def mark_diagnostic(self, reason: str):
        try:
            diag("user.marker", reason=reason, **self._diagnostic_state())
            self.add_log("[Chẩn đoán] Đã đánh dấu đổi VPN" if reason == "vpn_switch"
                         else "[Chẩn đoán] Đã đánh dấu mất kết nối / đứng hình")
        except Exception as exc:
            diag_exception("user.marker_failed", exc, reason=reason)

    def export_diagnostic_logs(self):
        suggested = str(Path.home() / f"fakeRemote-diagnostics-{datetime.now():%Y%m%d-%H%M%S}.zip")
        destination, _ = QFileDialog.getSaveFileName(self, "Xuất log chẩn đoán", suggested, "ZIP (*.zip)")
        if not destination:
            return
        if not destination.lower().endswith(".zip"):
            destination += ".zip"
        try:
            diag("user.export_requested", **self._diagnostic_state())
            exported = export_diagnostics(destination)
            QMessageBox.information(self, "Log chẩn đoán", f"Đã lưu log:\n{exported}")
        except Exception as exc:
            diag_exception("user.export_failed", exc)
            QMessageBox.warning(self, "Log chẩn đoán", "Không xuất được log. Hãy thử vị trí lưu khác.")

    def _load_config(self):
        cfg_file = _config_path()
        if not cfg_file.is_file():
            return
        try:
            data = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.upload_target = data.get("upload_target", self.upload_target)
            self.upload_album = data.get("upload_album", self.upload_album)
            self.auto_convert_video = bool(data.get("auto_convert_video", self.auto_convert_video))
            self.auto_update = bool(data.get("auto_update", True))
            self.direct_type_paste = bool(data.get("direct_type_paste", False))
            self.wheel_sensitivity = float(data.get("wheel_sensitivity", 1.0))
            self.vnc_port = int(data.get("vnc_port", self.vnc_port))
            self.media_port = int(data.get("media_port", self.media_port))
            uq = int(data.get("usb_jpeg_quality", self.usb_jpeg_quality) or 7)
            if uq in (6, 7, 8):
                self.usb_jpeg_quality = uq
            hb = int(data.get("h264_bitrate_kbps", self.h264_bitrate_kbps) or 12000)
            if hb in (3000, 6000, 12000, 20000):
                self.h264_bitrate_kbps = hb
            mf = int(data.get("max_fps", self.max_fps) or 0)
            if mf in (0, 15, 24, 30, 45, 60):
                self.max_fps = mf
            self.capcut_auto_send = bool(data.get("capcut_auto_send", False))
            watch_dir = data.get("capcut_watch_dir", "")
            if watch_dir and os.path.isdir(watch_dir):
                self.capcut_watch_dir = watch_dir
            self.capcut_include_subfolders = bool(data.get("capcut_include_subfolders", True))
            self.capcut_delete_after_send = bool(data.get("capcut_delete_after_send", False))
            cm = data.get("conn_mode", "usb")
            if cm in ("usb", "wifi"):
                self._conn_mode = cm
            svh = int(data.get("saved_vp_h", 0) or 0)
            if svh > 0:
                self._saved_vp_h = svh
            sw = int(data.get("win_w", 0) or 0)
            sh = int(data.get("win_h", 0) or 0)
            if sw >= 260 and sh >= 360:
                self._saved_win_size = (sw, sh)
            if "win_x" in data and "win_y" in data:
                self._saved_win_pos = (int(data["win_x"]), int(data["win_y"]))
            if "hotkey_qr" in data:
                self.hotkey_qr = str(data.get("hotkey_qr", ""))
            if "hotkey_capcut" in data:
                self.hotkey_capcut = str(data.get("hotkey_capcut", ""))
            if "hotkey_shot" in data:
                self.hotkey_shot = str(data.get("hotkey_shot", ""))
        except Exception:
            pass

    def _save_config(self):
        data = {
            "upload_target": self.upload_target,
            "upload_album": self.upload_album,
            "auto_convert_video": self.auto_convert_video,
            "auto_update": self.auto_update,
            "direct_type_paste": self.direct_type_paste,
            "wheel_sensitivity": self.wheel_sensitivity,
            "vnc_port": self.vnc_port,
            "media_port": self.media_port,
            "usb_jpeg_quality": self.usb_jpeg_quality,
            "h264_bitrate_kbps": self.h264_bitrate_kbps,
            "max_fps": self.max_fps,
            "capcut_auto_send": self.capcut_auto_send,
            "capcut_watch_dir": self.capcut_watch_dir,
            "capcut_include_subfolders": self.capcut_include_subfolders,
            "capcut_delete_after_send": self.capcut_delete_after_send,
            "conn_mode": self._conn_mode,
            "saved_vp_h": self._saved_vp_h,
            "hotkey_qr": self.hotkey_qr,
            "hotkey_capcut": self.hotkey_capcut,
            "hotkey_shot": self.hotkey_shot,
        }
        if self._saved_win_size is not None:
            data["win_w"], data["win_h"] = self._saved_win_size
        if self._saved_win_pos is not None:
            data["win_x"], data["win_y"] = self._saved_win_pos
        try:
            _config_path().write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _unregister_global_hotkeys(self):
        hwnd = int(self.winId())
        for hk_id in list(self._registered_hotkey_ids):
            try:
                user32.UnregisterHotKey(hwnd, hk_id)
            except Exception:
                pass
        self._registered_hotkey_ids.clear()

    def _register_global_hotkeys(self):
        self._unregister_global_hotkeys()
        hwnd = int(self.winId())
        if not hwnd:
            return
        for hk_id, seq_str in (
            (HOTKEY_ID_QR, self.hotkey_qr),
            (HOTKEY_ID_CAPCUT, self.hotkey_capcut),
            (HOTKEY_ID_SHOT, self.hotkey_shot),
        ):
            parsed = _parse_hotkey_win32(seq_str)
            if not parsed:
                continue
            mods, vk = parsed
            if user32.RegisterHotKey(hwnd, hk_id, mods, vk):
                self._registered_hotkey_ids.add(hk_id)
        self._update_qr_btn_tooltip()
        self._update_capcut_btn()

    def _update_qr_btn_tooltip(self):
        if not hasattr(self, "qr_btn"):
            return
        qr_hk = f" ({self.hotkey_qr})" if self.hotkey_qr else ""
        shot_hk = f" ({self.hotkey_shot})" if self.hotkey_shot else ""
        self.qr_btn.setToolTip(
            f"Chụp nhanh QR / Ảnh gửi sang iPhone\n"
            f"• Chuột trái{qr_hk}: Khoanh vùng QR/Ảnh trên PC → bắn thẳng vào Album Ảnh iPhone\n"
            f"• Chuột phải{shot_hk}: Chụp màn hình iPhone → copy vào Clipboard PC"
        )

    def _remember_window_geometry(self):
        if self.isMinimized() or self.isMaximized() or self.isFullScreen():
            return
        w, h = self.width(), self.height()
        if w >= 260 and h >= 360:
            self._saved_win_size = (w, h)
            self._saved_vp_h = max(self.viewport.height(), 200)
            self._saved_win_pos = (self.x(), self.y())
            self._save_config()

    def _apply_style(self):
        self.setStyleSheet("""
            QMainWindow, QDialog, QWidget {
                background-color: #0b0f19;
                color: #f1f5f9;
                font-family: "Segoe UI", sans-serif;
                font-size: 12px;
            }
            QToolTip {
                background-color: #1e293b;
                color: #f8fafc;
                border: 1px solid #38bdf8;
                border-radius: 5px;
                padding: 5px 8px;
                font-size: 11px;
            }
            QComboBox, QLineEdit, QTextEdit, QTableWidget {
                background-color: #111827;
                border: 1px solid #1f2937;
                border-radius: 6px;
                padding: 4px 8px;
                color: #f1f5f9;
            }
            QComboBox:hover, QLineEdit:focus {
                border-color: #10b981;
            }
            QComboBox::drop-down {
                border: none;
                width: 14px;
            }
            QPushButton, QToolButton {
                background-color: #161f30;
                border: 1px solid #263248;
                border-radius: 6px;
                padding: 4px 8px;
                color: #e2e8f0;
                font-weight: 600;
            }
            QPushButton:hover, QToolButton:hover {
                background-color: #1e293b;
                border-color: #10b981;
                color: #ffffff;
            }
            QPushButton#PrimaryBtn {
                background-color: #10b981;
                border-color: #34d399;
                color: #06281e;
                font-weight: 700;
            }
            QPushButton#PrimaryBtn:hover { background-color: #34d399; }
            QPushButton#AccentBtn {
                background-color: #0ea5e9;
                border-color: #38bdf8;
                color: #082f49;
                font-weight: 700;
            }
            QPushButton#AccentBtn:hover { background-color: #38bdf8; }
            QProgressBar {
                border: 1px solid #1f2937;
                border-radius: 6px;
                background: #111827;
                text-align: center;
                font-size: 10px;
                font-weight: 600;
                color: #f1f5f9;
                max-height: 14px;
            }
            QProgressBar::chunk {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #10b981, stop:1 #06b6d4);
                border-radius: 5px;
            }
            QTabWidget::pane {
                border: 1px solid #1f2937;
                border-radius: 6px;
                background: #0f172a;
            }
            QTabBar::tab {
                background-color: #161f30;
                color: #94a3b8;
                padding: 7px 14px;
                border-top-left-radius: 6px;
                border-top-right-radius: 6px;
                margin-right: 3px;
            }
            QTabBar::tab:selected {
                background-color: #10b981;
                color: #06281e;
                font-weight: 700;
            }
            QHeaderView::section {
                background-color: #161f30;
                color: #94a3b8;
                padding: 5px;
                border: none;
                border-bottom: 1px solid #1f2937;
            }
        """)

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # --- Slim Compact Toolbar (34px) ---
        self.tb_widget = QWidget()
        self.tb_widget.setFixedHeight(34)
        self.tb_widget.setStyleSheet("background-color: #111827; border-bottom: 1px solid #1f2937;")
        tb = QHBoxLayout(self.tb_widget)
        tb.setContentsMargins(4, 3, 4, 3)
        tb.setSpacing(3)

        self.mode_combo = QComboBox()
        self.mode_combo.setFocusPolicy(Qt.NoFocus)
        self.mode_combo.setFixedSize(42, 26)
        self.mode_combo.setStyleSheet(
            "QComboBox { padding: 2px 4px; font-size: 11px; font-weight: 600; }"
            "QComboBox::drop-down { width: 0px; border: none; }"
        )
        self.mode_combo.addItem("USB", "usb")
        self.mode_combo.addItem("Wi-Fi", "wifi")
        self.mode_combo.setToolTip("Chọn chế độ kết nối cố định (USB hoặc Wi-Fi — không bao giờ tự nhảy chế độ)")
        self.mode_combo.activated.connect(self._on_mode_changed)
        tb.addWidget(self.mode_combo)

        self.dev_combo = QComboBox()
        self.dev_combo.setEditable(False)
        self.dev_combo.setFocusPolicy(Qt.NoFocus)
        self.dev_combo.setFixedHeight(26)
        self.dev_combo.setMinimumWidth(60)
        self.dev_combo.setStyleSheet(
            "QComboBox { padding: 2px 6px; font-size: 11px; }"
            "QComboBox::drop-down { width: 0px; border: none; }"
        )
        self.dev_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.dev_combo.setMinimumContentsLength(10)
        self.dev_combo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.dev_combo.activated.connect(self._on_device_chosen)
        tb.addWidget(self.dev_combo, 1)

        _tb_btn_css = "QToolButton { padding: 2px; font-size: 13px; }"

        self.scan_btn = QToolButton()
        self.scan_btn.setText("↻")
        self.scan_btn.setFixedSize(28, 26)
        self.scan_btn.setStyleSheet(_tb_btn_css)
        self.scan_btn.setFocusPolicy(Qt.NoFocus)
        self.scan_btn.setToolTip(
            "Kết nối lại / Quét lại thiết bị\n"
            "• Nếu đang mất kết nối (qua USB): tự bật lại app fakeRemote trên iPhone rồi nối lại\n"
            "• Chuột phải: Ép bật lại app fakeRemote trên iPhone qua USB"
        )
        self.scan_btn.clicked.connect(self.reload_connection)
        self.scan_btn.setContextMenuPolicy(Qt.CustomContextMenu)
        self.scan_btn.customContextMenuRequested.connect(lambda _pos: self.reload_connection(force_launch_app=True))
        tb.addWidget(self.scan_btn)

        self.qr_btn = QToolButton()
        self.qr_btn.setIcon(_make_qr_icon())
        self.qr_btn.setIconSize(QSize(15, 15))
        self.qr_btn.setFixedSize(28, 26)
        self.qr_btn.setStyleSheet(_tb_btn_css)
        self.qr_btn.setFocusPolicy(Qt.NoFocus)
        self.qr_btn.setToolTip(
            "Chụp nhanh QR / Ảnh gửi sang iPhone\n"
            "• Chuột trái: Khoanh vùng QR/Ảnh trên PC → bắn thẳng vào Album Ảnh iPhone\n"
            "• Chuột phải: Chụp màn hình iPhone → copy vào Clipboard PC"
        )
        self.qr_btn.clicked.connect(self.start_qr_snip)
        self.qr_btn.setContextMenuPolicy(Qt.CustomContextMenu)
        self.qr_btn.customContextMenuRequested.connect(self.capture_iphone_screen_to_clipboard)
        tb.addWidget(self.qr_btn)

        self.capcut_btn = QToolButton()
        cap_ico = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "capcut.png"
        if not cap_ico.is_file():
            cap_ico = Path(__file__).resolve().parent / "capcut.png"
        if cap_ico.is_file():
            self.capcut_btn.setIcon(QIcon(str(cap_ico)))
            self.capcut_btn.setIconSize(QSize(16, 16))
        else:
            self.capcut_btn.setIcon(_make_capcut_icon())
            self.capcut_btn.setIconSize(QSize(16, 16))
        self.capcut_btn.setFixedSize(28, 26)
        self.capcut_btn.setCheckable(True)
        self.capcut_btn.setFocusPolicy(Qt.NoFocus)
        self.capcut_btn.clicked.connect(self.toggle_capcut_auto_send)
        tb.addWidget(self.capcut_btn)

        self.log_btn = QToolButton()
        self.log_btn.setText("📋")
        self.log_btn.setFixedSize(28, 26)
        self.log_btn.setStyleSheet(_tb_btn_css)
        self.log_btn.setCheckable(True)
        self.log_btn.setFocusPolicy(Qt.NoFocus)
        self.log_btn.setToolTip(
            "Theo dõi FakeInfo Syslog qua USB (app không phát hiện)\n"
            "• Chuột trái: Bật / Tắt bắt log trực tiếp\n"
            "• Chuột phải: Mở cửa sổ xem chi tiết log"
        )
        self.log_btn.clicked.connect(self.toggle_syslog_watcher)
        self.log_btn.setContextMenuPolicy(Qt.CustomContextMenu)
        self.log_btn.customContextMenuRequested.connect(self.open_syslog_dialog)
        tb.addWidget(self.log_btn)

        self.setup_btn = QToolButton()
        self.setup_btn.setText("⚙")
        self.setup_btn.setFixedSize(28, 26)
        self.setup_btn.setStyleSheet(_tb_btn_css)
        self.setup_btn.setFocusPolicy(Qt.NoFocus)
        self.setup_btn.setToolTip("Cài đặt Album, CapCut Auto-Send, FFmpeg & Duyệt ảnh iPhone")
        self.setup_btn.clicked.connect(self.open_setup)
        tb.addWidget(self.setup_btn)

        root.addWidget(self.tb_widget)

        # --- Single-Row 3-Zone Status Strip (22px): [7/24 Stats/Upload] | [10/24 = 5 VPN + 5 Fake Model·iOS] | [7/24 RRS] ---
        self.st_widget = QWidget()
        self.st_widget.setFixedHeight(28)
        self.st_widget.setStyleSheet("background-color: #0b0f19; border-bottom: 1px solid #1e293b;")
        st = QHBoxLayout(self.st_widget)
        st.setContentsMargins(6, 2, 6, 2)
        st.setSpacing(5)

        # Zone 1 (1/3): Connection dot + FPS·ms (swaps to full-column Progress % while uploading)
        left_st = QWidget()
        left_st.setStyleSheet("background: transparent; border: none;")
        left_st.setMinimumWidth(0)
        left_st.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        left_lay = QHBoxLayout(left_st)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(4)

        self.status_lbl = QLabel("●")
        self.status_lbl.setStyleSheet("color: #8b949e; font-size: 11px;")
        self.status_lbl.setToolTip("Đang tìm iPhone...")
        left_lay.addWidget(self.status_lbl)

        self.fps_lbl = QLabel("— FPS")
        self.fps_lbl.setStyleSheet("color: #64748b; font-size: 10.5px; font-weight: 600;")
        self.fps_lbl.setMinimumWidth(0)
        self.fps_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.fps_lbl.setAlignment(Qt.AlignCenter)
        self.fps_lbl.setToolTip("Tốc độ khung hình, độ trễ & lưu lượng thực tế")
        left_lay.addWidget(self.fps_lbl, 1)

        self.progress = QProgressBar()
        self.progress.setFixedHeight(15)
        self.progress.setMinimumWidth(0)
        self.progress.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.progress.setFormat("Đang gửi... %p%")
        self.progress.setValue(0)
        self.progress.hide()
        left_lay.addWidget(self.progress, 1)

        st.addWidget(left_st, 7)

        self.vpn_div = QFrame()
        self.vpn_div.setFrameShape(QFrame.VLine)
        self.vpn_div.setFixedWidth(1)
        self.vpn_div.setStyleSheet("background-color: #1e293b; border: none;")
        st.addWidget(self.vpn_div)

        # Zone 2 (4/8): Split 50/50 into [2/8 VPN] | [2/8 Fake Model·iOS]
        mid_st = QWidget()
        mid_st.setStyleSheet("background: transparent; border: none;")
        mid_st.setMinimumWidth(0)
        mid_st.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        mid_lay = QHBoxLayout(mid_st)
        mid_lay.setContentsMargins(0, 0, 0, 0)
        mid_lay.setSpacing(4)

        self.vpn_btn = QPushButton("")
        self.vpn_btn.setFocusPolicy(Qt.NoFocus)
        self.vpn_btn.setCursor(Qt.PointingHandCursor)
        self.vpn_btn.setFixedHeight(26)
        self.vpn_btn.setMinimumWidth(0)
        self.vpn_btn.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.vpn_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; padding: 0px; }"
            "QPushButton:hover { background-color: rgba(148, 163, 184, 0.10); border-radius: 3px; }"
        )
        self.vpn_btn.setToolTip("Vị trí VPN & IP trên iPhone — Bấm để Check IP lại ngay")
        self.vpn_btn.clicked.connect(lambda: self._poll_active_rrs(force_vpn=True))

        vpn_inner = QHBoxLayout(self.vpn_btn)
        vpn_inner.setContentsMargins(0, 0, 1, 0)
        vpn_inner.setSpacing(1)

        self.vpn_icon_lbl = QLabel("🛡️")
        self.vpn_icon_lbl.setFixedWidth(13)
        self.vpn_icon_lbl.setAlignment(Qt.AlignCenter)
        self.vpn_icon_lbl.setStyleSheet("color: #64748b; font-size: 12px; background: transparent;")
        self.vpn_icon_lbl.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        vpn_inner.addWidget(self.vpn_icon_lbl)

        vpn_text_col = QVBoxLayout()
        vpn_text_col.setContentsMargins(0, 0, 0, 0)
        vpn_text_col.setSpacing(0)

        self.vpn_loc_lbl = QLabel("—")
        self.vpn_loc_lbl.setMinimumWidth(0)
        self.vpn_loc_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.vpn_loc_lbl.setAlignment(Qt.AlignCenter)
        self.vpn_loc_lbl.setStyleSheet("color: #64748b; font-size: 10px; font-weight: 700; background: transparent;")
        self.vpn_loc_lbl.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        vpn_text_col.addWidget(self.vpn_loc_lbl, 1)

        self.vpn_ip_lbl = QLabel("")
        self.vpn_ip_lbl.setMinimumWidth(0)
        self.vpn_ip_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.vpn_ip_lbl.setAlignment(Qt.AlignCenter)
        self.vpn_ip_lbl.setStyleSheet("color: #f8fafc; font-size: 9.5px; font-weight: 700; background: transparent;")
        self.vpn_ip_lbl.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.vpn_ip_lbl.hide()
        vpn_text_col.addWidget(self.vpn_ip_lbl, 1)

        vpn_inner.addLayout(vpn_text_col, 1)
        mid_lay.addWidget(self.vpn_btn, 6)

        mid_div = QFrame()
        mid_div.setFrameShape(QFrame.VLine)
        mid_div.setFixedWidth(1)
        mid_div.setStyleSheet("background-color: #1e293b; border: none;")
        mid_lay.addWidget(mid_div)

        self.fake_info_box = QWidget()
        self.fake_info_box.setFixedHeight(26)
        self.fake_info_box.setMinimumWidth(0)
        self.fake_info_box.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.fake_info_box.setStyleSheet("background: transparent; border: none;")
        self.fake_info_box.setToolTip("Model iPhone & phiên bản iOS đang fake (FakeInfo)")
        fi_col = QVBoxLayout(self.fake_info_box)
        fi_col.setContentsMargins(0, 0, 0, 0)
        fi_col.setSpacing(0)

        self.fake_model_lbl = QLabel("—")
        self.fake_model_lbl.setMinimumWidth(0)
        self.fake_model_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.fake_model_lbl.setAlignment(Qt.AlignCenter)
        self.fake_model_lbl.setStyleSheet("color: #64748b; font-size: 10px; font-weight: 700; background: transparent;")
        fi_col.addWidget(self.fake_model_lbl, 1)

        self.fake_ios_lbl = QLabel("")
        self.fake_ios_lbl.setMinimumWidth(0)
        self.fake_ios_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.fake_ios_lbl.setAlignment(Qt.AlignCenter)
        self.fake_ios_lbl.setStyleSheet("color: #f8fafc; font-size: 9.5px; font-weight: 700; background: transparent;")
        self.fake_ios_lbl.hide()
        fi_col.addWidget(self.fake_ios_lbl, 1)

        mid_lay.addWidget(self.fake_info_box, 4)

        st.addWidget(mid_st, 10)

        st_div = QFrame()
        st_div.setFrameShape(QFrame.VLine)
        st_div.setFixedWidth(1)
        st_div.setStyleSheet("background-color: #1e293b; border: none;")
        st.addWidget(st_div)

        # Zone 3 (7/24 = same width as FPS): Active RRS Name
        self.rrs_lbl = QLabel("—")
        self.rrs_lbl.setStyleSheet("color: #64748b; font-size: 10.5px; font-weight: 600;")
        self.rrs_lbl.setMinimumWidth(0)
        self.rrs_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.rrs_lbl.setAlignment(Qt.AlignCenter)
        self.rrs_lbl.setToolTip("Tên RRS đang chạy trên iPhone")
        st.addWidget(self.rrs_lbl, 7)

        self.fake_badge = QPushButton("LOG: OFF")
        self.fake_badge.setFocusPolicy(Qt.NoFocus)
        self.fake_badge.setCursor(Qt.PointingHandCursor)
        self.fake_badge.setFixedHeight(16)
        self.fake_badge.setStyleSheet(
            "QPushButton { background-color: #161f30; color: #64748b; border: 1px solid #1f2937; "
            "border-radius: 4px; padding: 0px 5px; font-size: 10px; font-weight: 700; }"
            "QPushButton:hover { border-color: #38bdf8; }"
        )
        self.fake_badge.setToolTip("Bấm để mở cửa sổ xem FakeInfo Syslog")
        self.fake_badge.clicked.connect(self.open_syslog_dialog)
        self.fake_badge.hide()
        st.addWidget(self.fake_badge)

        root.addWidget(self.st_widget)

        # --- Native Single-Process Qt6 VNC Viewport (zero vnc_core.exe, zero minimize black-screen bugs) ---
        self.viewport = NativeVNCViewport(
            self,
            paste_media_handler=self._try_paste_clipboard_media,
            direct_type_paste_handler=self._try_direct_type_paste,
            pre_paste_text_handler=self._sync_pc_clipboard_before_paste,
            interact_sync_handler=self._sync_pc_clipboard_on_interact,
        )
        self.viewport.fb_resized.connect(self._on_vnc_fb_resized)
        self.viewport.connected_signal.connect(self._on_vnc_connected)
        self.viewport.disconnected_signal.connect(self._on_vnc_disconnected)
        self.viewport.files_dropped.connect(self.start_upload)
        self.viewport.set_wheel_sensitivity(self.wheel_sensitivity)
        root.addWidget(self.viewport, 1)

        # Full-desktop QR / Image Snip Overlay
        self.snip_overlay = ScreenSnipOverlay(self)
        self.snip_overlay.captured.connect(self._on_qr_snipped)

    def _viewport_global_rect(self) -> QRect:
        return QRect(self.viewport.mapToGlobal(QPoint(0, 0)), self.viewport.size())

    def _top_chrome_height(self) -> int:
        if hasattr(self, "tb_widget") and hasattr(self, "st_widget"):
            h = self.tb_widget.height() + self.st_widget.height()
            if h > 0:
                return h
        return self._top_chrome_h

    def _frame_extra_size_phys(self) -> tuple[int, int]:
        """Exact physical-pixel overhead of Win32 outer window rect (incl. invisible DWM resize borders)
        plus our top toolbar & status bar. Matches WM_SIZING's RECT coordinate space."""
        dpr = self.devicePixelRatioF() or 1.0
        top_chrome_phys = int(round(self._top_chrome_height() * dpr))
        hwnd = int(self.winId())
        wr = wt.RECT()
        cr = wt.RECT()
        if hwnd and user32.GetWindowRect(hwnd, ctypes.byref(wr)) and user32.GetClientRect(hwnd, ctypes.byref(cr)):
            nc_w = max((wr.right - wr.left) - (cr.right - cr.left), 0)
            nc_h = max((wr.bottom - wr.top) - (cr.bottom - cr.top), 0)
            return nc_w, nc_h + top_chrome_phys
        fg = self.frameGeometry()
        g = self.geometry()
        extra_w = int(round(max(fg.width() - g.width(), 0) * dpr))
        extra_h = int(round(max(fg.height() - g.height(), 0) * dpr)) + top_chrome_phys
        return extra_w, extra_h

    def _min_viewport_size(self) -> tuple[int, int]:
        """True minimum viewport (w, h) bounded by toolbar width and locked to exact iPhone aspect ratio."""
        tb_min = self.tb_widget.minimumSizeHint().width() if hasattr(self, "tb_widget") else 260
        min_w = max(tb_min, 260)
        aspect = self._phone_aspect if self._phone_aspect > 0 else (752.0 / 1338.0)
        min_h = max(int(round(min_w / aspect)), 300)
        return min_w, min_h

    def _snap_window_to_aspect(self, target_viewport_h: int | None = None):
        if self.isMinimized() or self.isMaximized() or self.isFullScreen():
            return
        chrome_h = self._top_chrome_height()
        min_w, min_h = self._min_viewport_size()
        self.setMinimumSize(min_w, min_h + chrome_h)
        vp_h = target_viewport_h if target_viewport_h else max(self.viewport.height(), min_h)
        vp_h = max(vp_h, min_h)
        vp_w = max(int(round(vp_h * self._phone_aspect)), min_w)
        vp_h = max(int(round(vp_w / self._phone_aspect)), min_h)
        self.resize(vp_w, vp_h + chrome_h)

    def nativeEvent(self, eventType, message):
        if eventType in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            msg = wt.MSG.from_address(int(message))
            if msg.message == WM_HOTKEY:
                self.viewport.release_modifiers()
                hk_id = int(msg.wParam)
                if hk_id == HOTKEY_ID_QR:
                    QTimer.singleShot(0, self.start_qr_snip)
                    return True, 1
                elif hk_id == HOTKEY_ID_CAPCUT:
                    QTimer.singleShot(0, self.toggle_capcut_auto_send)
                    return True, 1
                elif hk_id == HOTKEY_ID_SHOT:
                    QTimer.singleShot(0, self.capture_iphone_screen_to_clipboard)
                    return True, 1
            elif msg.message == WM_SIZING:
                if not self.isMinimized() and not self.isMaximized() and not self.isFullScreen():
                    edge = int(msg.wParam)
                    rect = ctypes.cast(int(msg.lParam), ctypes.POINTER(wt.RECT)).contents
                    extra_w, extra_h = self._frame_extra_size_phys()
                    dpr = self.devicePixelRatioF() or 1.0
                    min_w_log, min_h_log = self._min_viewport_size()
                    min_vp_w = max(int(round(min_w_log * dpr)), 200)
                    min_vp_h = max(int(round(min_h_log * dpr)), 300)
                    aspect = self._phone_aspect if self._phone_aspect > 0 else (752.0 / 1338.0)

                    cur_vp_w = max((rect.right - rect.left) - extra_w, min_vp_w)
                    cur_vp_h = max((rect.bottom - rect.top) - extra_h, min_vp_h)

                    if edge in (WMSZ_LEFT, WMSZ_RIGHT):
                        new_vp_w = max(cur_vp_w, min_vp_w)
                        new_vp_h = max(int(round(new_vp_w / aspect)), min_vp_h)
                        new_vp_w = max(int(round(new_vp_h * aspect)), min_vp_w)
                    elif edge in (WMSZ_TOP, WMSZ_BOTTOM):
                        new_vp_h = max(cur_vp_h, min_vp_h)
                        new_vp_w = max(int(round(new_vp_h * aspect)), min_vp_w)
                        new_vp_h = max(int(round(new_vp_w / aspect)), min_vp_h)
                    else:
                        # Corner drag: follow the dominant axis
                        if cur_vp_w / aspect >= cur_vp_h:
                            new_vp_w = max(cur_vp_w, min_vp_w)
                            new_vp_h = max(int(round(new_vp_w / aspect)), min_vp_h)
                        else:
                            new_vp_h = max(cur_vp_h, min_vp_h)
                            new_vp_w = max(int(round(new_vp_h * aspect)), min_vp_w)

                    new_w = new_vp_w + extra_w
                    new_h = new_vp_h + extra_h
                    if edge in (WMSZ_LEFT, WMSZ_TOPLEFT, WMSZ_BOTTOMLEFT):
                        rect.left = rect.right - new_w
                    else:
                        rect.right = rect.left + new_w
                    if edge in (WMSZ_TOP, WMSZ_TOPLEFT, WMSZ_TOPRIGHT):
                        rect.top = rect.bottom - new_h
                    else:
                        rect.bottom = rect.top + new_h
                    return True, 1
            elif msg.message == WM_EXITSIZEMOVE:
                if not self.isMinimized() and not self.isMaximized() and not self.isFullScreen():
                    QTimer.singleShot(0, self._remember_window_geometry)
        return super().nativeEvent(eventType, message)

    def _fit_font_px(self, widget: QWidget, text: str, bold: bool = True, max_px: float | None = None, min_px: float = 6.5) -> float:
        """Largest font size (px) whose rendered width AND height both fit cleanly inside `widget`."""
        avail_w = widget.width() - 2
        avail_h = (widget.height() if widget.height() > 6 else 18) - 1
        cap = min(max_px if max_px is not None else float(avail_h), float(avail_h))
        if avail_w <= 10 or not text:
            return min(cap, 11.0)
        px = round(cap * 2.0) / 2.0
        while px > min_px:
            f = QFont("Segoe UI")
            f.setPixelSize(max(1, int(px + 0.5)))
            f.setWeight(QFont.Bold if bold else QFont.DemiBold)
            fm = QFontMetricsF(f)
            if fm.height() <= avail_h + 1 and (fm.horizontalAdvance(text) + 1) <= avail_w:
                return px
            px = round(px - 0.5, 1)
        return min_px

    def _apply_all_status_fonts(self):
        if hasattr(self, "fps_lbl"):
            px = self._fit_font_px(self.fps_lbl, self.fps_lbl.text(), bold=True)
            self.fps_lbl.setStyleSheet(f"color: {self._fps_color}; font-size: {px}px; font-weight: 700;")
        if hasattr(self, "vpn_loc_lbl"):
            loc_txt = self.vpn_loc_lbl.text()
            ip_txt = self.vpn_ip_lbl.text() if hasattr(self, "vpn_ip_lbl") else ""
            has_ip = bool(ip_txt) and self.vpn_ip_lbl.isVisible()
            loc_px = self._fit_font_px(
                self.vpn_loc_lbl, loc_txt, bold=True, max_px=(10.5 if has_ip else 13.0), min_px=6.0
            )
            self.vpn_loc_lbl.setStyleSheet(
                f"color: {self._vpn_color}; font-size: {loc_px}px; font-weight: 700; background: transparent;"
            )
            if has_ip:
                ip_col = "#f8fafc" if self._vpn_color == "#38bdf8" else "#fde68a"
                ip_px = self._fit_font_px(self.vpn_ip_lbl, ip_txt, bold=True, max_px=10.5, min_px=6.5)
                self.vpn_ip_lbl.setStyleSheet(
                    f"color: {ip_col}; font-size: {ip_px}px; font-weight: 700; background: transparent;"
                )
        if hasattr(self, "fake_model_lbl"):
            m_txt = self.fake_model_lbl.text()
            ios_txt = self.fake_ios_lbl.text() if hasattr(self, "fake_ios_lbl") else ""
            has_ios = bool(ios_txt) and self.fake_ios_lbl.isVisible()
            m_px = self._fit_font_px(
                self.fake_model_lbl, m_txt, bold=True, max_px=(10.5 if has_ios else 13.0), min_px=6.0
            )
            self.fake_model_lbl.setStyleSheet(
                f"color: {self._fake_info_color}; font-size: {m_px}px; font-weight: 700; background: transparent;"
            )
            if has_ios:
                ios_px = self._fit_font_px(self.fake_ios_lbl, ios_txt, bold=True, max_px=10.5, min_px=6.5)
                self.fake_ios_lbl.setStyleSheet(
                    f"color: #f8fafc; font-size: {ios_px}px; font-weight: 700; background: transparent;"
                )
        if hasattr(self, "rrs_lbl"):
            raw = getattr(self, "_rrs_raw_text", self.rrs_lbl.text())
            px = self._fit_font_px(self.rrs_lbl, raw, bold=False, min_px=6.5)
            self.rrs_lbl.setStyleSheet(f"color: {self._rrs_color}; font-size: {px}px; font-weight: 600;")
            self.rrs_lbl.setText(raw)

    def _update_responsive_status_font(self):
        if not hasattr(self, "st_widget"):
            return
        self._st_font_px = 18.0
        self._apply_all_status_fonts()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_responsive_status_font()
        if hasattr(self, "overlay") and self.overlay.isVisible():
            self.overlay.setGeometry(self._viewport_global_rect())

    def _read_pc_clipboard_text(self) -> str:
        """Read live Windows UTF-16 clipboard directly via Win32 (bypasses Qt unfocused cache), with QClipboard fallback."""
        if user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            for _ in range(3):
                if user32.OpenClipboard(0):
                    try:
                        h_data = user32.GetClipboardData(CF_UNICODETEXT)
                        if h_data:
                            ptr = kernel32.GlobalLock(h_data)
                            if ptr:
                                try:
                                    raw = ctypes.wstring_at(ptr)
                                    return raw.replace("\r\n", "\n")
                                finally:
                                    kernel32.GlobalUnlock(h_data)
                    except Exception:
                        pass
                    finally:
                        user32.CloseClipboard()
                    break
                time.sleep(0.008)
        try:
            txt = QApplication.clipboard().text() or ""
            return txt.replace("\r\n", "\n")
        except Exception:
            return ""

    def _check_win32_clipboard_seq(self):
        if self._suppress_pc_clip_event or self._closing:
            return
        seq = int(user32.GetClipboardSequenceNumber() or 0)
        if seq and seq != self._last_win_clip_seq:
            self._last_win_clip_seq = seq
            self._handle_pc_clipboard_update(retry_count=2)

    def _on_pc_clipboard_changed(self):
        if self._suppress_pc_clip_event or self._closing:
            return
        self._last_win_clip_seq = int(user32.GetClipboardSequenceNumber() or 0)
        self._handle_pc_clipboard_update(retry_count=2)

    def _handle_pc_clipboard_update(self, retry_count: int = 0):
        if self._suppress_pc_clip_event or self._closing:
            return
        text = self._read_pc_clipboard_text()
        if not text:
            if retry_count > 0 and user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
                QTimer.singleShot(70, lambda rc=retry_count - 1: self._handle_pc_clipboard_update(rc))
            return
        with self._clip_lock:
            if text == self._last_pushed_clip:
                return
            self._clip_push_gen += 1
            gen = self._clip_push_gen
            self._last_pc_clip_ts = time.monotonic()
        self._push_clipboard_async(text, gen)

    def _sync_pc_clipboard_on_interact(self):
        """Fast-path check on window focus/click: skip OpenClipboard completely if sequence unchanged & already confirmed."""
        if self._suppress_pc_clip_event or self._closing:
            return
        seq = int(user32.GetClipboardSequenceNumber() or 0)
        with self._clip_lock:
            already_synced = bool(self._last_pushed_clip) and seq == self._last_win_clip_seq
        if already_synced:
            return
        self._last_win_clip_seq = seq
        text = self._read_pc_clipboard_text()
        if not text:
            return
        with self._clip_lock:
            if text == self._last_pushed_clip:
                return
            self._clip_push_gen += 1
            gen = self._clip_push_gen
            self._last_pc_clip_ts = time.monotonic()
        self._push_clipboard_async(text, gen)

    def _sync_pc_clipboard_before_paste(self):
        """Zero-delay fast-path before Ctrl+V: skip HTTP if already synced; only push when text genuinely changed."""
        if self._closing:
            return
        diag("clipboard.pre_paste_sync", viewer=self._diagnostic_session,
             push_inflight=self._clip_push_inflight)
        seq = int(user32.GetClipboardSequenceNumber() or 0)
        with self._clip_lock:
            if seq and seq == self._last_win_clip_seq and self._last_pushed_clip and self._clip_push_inflight == 0:
                return
        text = self._read_pc_clipboard_text()
        if not text:
            return
        if seq:
            self._last_win_clip_seq = seq
        wait_ev = None
        with self._clip_lock:
            if text == self._last_pushed_clip and self._clip_push_inflight == 0:
                return
            if self._clip_push_inflight > 0 and text == self._clip_inflight_text:
                wait_ev = self._clip_inflight_done
        if wait_ev is not None:
            wait_ev.wait(timeout=0.25)
            with self._clip_lock:
                if text == self._last_pushed_clip:
                    return
        host, port, _ = self.resolve_endpoint("media")
        if not host or not port:
            return
        with self._clip_lock:
            self._clip_push_gen += 1
            gen = self._clip_push_gen
            self._last_pc_clip_ts = time.monotonic()
            self._clip_push_inflight += 1
        url = f"http://{host}:{port}/api/clipboard"
        try:
            r = self._clip_session.post(
                url,
                data=text.encode("utf-8"),
                headers={"Content-Type": "text/plain; charset=utf-8"},
                timeout=0.35,
            )
            if r.status_code == 200:
                with self._clip_lock:
                    if gen == self._clip_push_gen:
                        self._last_pushed_clip = text
                        self._last_ios_clip = text
        except Exception:
            pass
        finally:
            with self._clip_lock:
                self._clip_push_inflight = max(0, self._clip_push_inflight - 1)

    def _push_clipboard_async(self, text: str, gen: int | None = None):
        host, port, _ = self.resolve_endpoint("media")
        if not host or not port:
            return
        if gen is None:
            with self._clip_lock:
                self._clip_push_gen += 1
                gen = self._clip_push_gen
                self._last_pc_clip_ts = time.monotonic()
        url = f"http://{host}:{port}/api/clipboard"
        payload = text.encode("utf-8")
        done_ev = threading.Event()
        with self._clip_lock:
            self._clip_push_inflight += 1
            self._clip_inflight_text = text
            self._clip_inflight_done = done_ev

        def _send():
            try:
                r = self._clip_session.post(
                    url,
                    data=payload,
                    headers={"Content-Type": "text/plain; charset=utf-8"},
                    timeout=1.5,
                )
                if r.status_code == 200:
                    with self._clip_lock:
                        if gen == self._clip_push_gen:
                            self._last_pushed_clip = text
                            self._last_ios_clip = text
            except Exception:
                pass
            finally:
                with self._clip_lock:
                    self._clip_push_inflight = max(0, self._clip_push_inflight - 1)
                done_ev.set()

        threading.Thread(target=_send, name="fakeRemote-clipboard-push", daemon=True).start()

    def _poll_ios_clipboard(self):
        if self._clip_poll_busy or self._closing:
            return
        if not self.isVisible() or self.isMinimized():
            return
        if self.scan_worker and self.scan_worker.isRunning():
            return
        if not self.viewport.is_connected():
            return
        with self._clip_lock:
            if self._clip_push_inflight > 0 or (time.monotonic() - self._last_pc_clip_ts) < 1.8:
                return
            poll_gen = self._clip_push_gen
        host, port, _ = self.resolve_endpoint("media")
        if not host:
            return
        self._clip_poll_busy = True
        url = f"http://{host}:{port}/api/clipboard"

        def _fetch():
            try:
                r = _diagnostic_get(url, timeout=1.5)
                if r.status_code == 200:
                    data = r.json()
                    if data.get("ok"):
                        ios_text = (data.get("text") or "").replace("\r\n", "\n")
                        emit_text = None
                        with self._clip_lock:
                            # Discard stale poll if PC clipboard changed or pushed while GET was in flight
                            if (
                                poll_gen != self._clip_push_gen
                                or self._clip_push_inflight > 0
                                or (time.monotonic() - self._last_pc_clip_ts) < 1.8
                            ):
                                return
                            if not ios_text:
                                # iOS pasteboard was wiped/cleared (e.g. FakeInfo wipe): unlatch PC push state!
                                self._last_pushed_clip = ""
                                self._last_ios_clip = ""
                            elif ios_text != self._last_ios_clip and ios_text != self._last_pushed_clip:
                                self._last_ios_clip = ios_text
                                self._last_pushed_clip = ios_text
                                emit_text = ios_text
                        if emit_text:
                            self.ios_clip_received.emit(emit_text)
            except Exception as exc:
                diag_exception("clipboard.poll_failed", exc, generation=poll_gen)
            finally:
                self._clip_poll_busy = False

        threading.Thread(target=_fetch, name="fakeRemote-clipboard-pull", daemon=True).start()

    def _apply_ios_clipboard_to_pc(self, text: str):
        self._suppress_pc_clip_event = True
        try:
            QApplication.clipboard().setText(text)
            self._last_win_clip_seq = int(user32.GetClipboardSequenceNumber() or 0)
        finally:
            self._suppress_pc_clip_event = False

    def _poll_external_drag(self):
        my_hwnd = int(self.winId())
        if not self.isVisible() or self.isMinimized() or user32.IsIconic(my_hwnd):
            self._dragging_from_outside = False
            if self.overlay.isVisible():
                self.overlay.hide()
            return

        lbtn_down = bool(user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000)
        if not lbtn_down:
            self._dragging_from_outside = False
            if self.overlay.isVisible():
                self.overlay.hide()
            return

        global_pos = QCursor.pos()
        vp_rect = self._viewport_global_rect()
        inside = vp_rect.contains(global_pos)

        # Only show DropOverlay when fakeRemote is actually visible under the cursor (not covered by another app)
        if inside:
            pt = wt.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            hit_hwnd = user32.WindowFromPoint(pt)
            root_hwnd = user32.GetAncestor(hit_hwnd, GA_ROOT) if hit_hwnd else 0
            overlay_hwnd = int(self.overlay.winId()) if self.overlay.isVisible() else 0
            if root_hwnd not in (my_hwnd, overlay_hwnd):
                inside = False

        if not inside:
            self._dragging_from_outside = True
            if self.overlay.isVisible():
                self.overlay.hide()
        elif self._dragging_from_outside:
            self.overlay.show_over(vp_rect)

    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent):
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            self.start_upload(paths)

    def _try_direct_type_paste(self) -> bool:
        """Type single-line printable ASCII directly over HID on Ctrl+V when enabled in Settings."""
        if not self.direct_type_paste or self._closing:
            return False
        text = self._read_pc_clipboard_text()
        if not text:
            return False
        clean = text.rstrip("\r\n")
        if not clean or len(clean) > 400 or "\n" in clean or "\r" in clean:
            return False
        if not all(0x20 <= ord(ch) <= 0x7E for ch in clean):
            return False
        # Skip direct HID typing if text contains US/UK layout-ambiguous symbols (# @ " ~ \ |) so paste stays 100% exact
        if any(ch in '#@"~\\|' for ch in clean):
            return False
        return self.viewport.type_ascii_text(clean)

    def _try_paste_clipboard_media(self) -> bool:
        """If Windows clipboard holds a screenshot/image or copied files, upload them straight to iPhone."""
        # Fast Win32 format check (~0.01ms) to avoid slow Windows OLE mimeData() COM queries on plain-text Ctrl+V
        has_file_fmt = bool(user32.IsClipboardFormatAvailable(CF_HDROP))
        has_img_fmt = bool(
            user32.IsClipboardFormatAvailable(CF_DIB)
            or user32.IsClipboardFormatAvailable(CF_BITMAP)
            or user32.IsClipboardFormatAvailable(CF_DIBV5)
        )
        if not has_file_fmt and not has_img_fmt:
            return False

        clip = QApplication.clipboard()
        mime = clip.mimeData()
        if not mime:
            return False

        # 1. Copied files/videos/photos from Windows Explorer (Ctrl+C -> Ctrl+V)
        if has_file_fmt and mime.hasUrls():
            paths = [u.toLocalFile() for u in mime.urls() if u.isLocalFile() and os.path.isfile(u.toLocalFile())]
            if paths:
                self.start_upload(paths)
                return True

        # 2. Screenshot (Win+Shift+S) or copied image -> save temp PNG & push straight to iPhone Photos
        if has_img_fmt and mime.hasImage():
            img = clip.image()
            if not img.isNull():
                tmp_path = os.path.join(
                    tempfile.gettempdir(), f"fakeRemote_clip_{int(time.time() * 1000)}.png"
                )
                if img.save(tmp_path, "PNG"):
                    self._temp_paste_files.add(tmp_path)
                    self.start_upload([tmp_path])
                    return True
        return False

    def keyPressEvent(self, event):
        self.viewport.keyPressEvent(event)

    def keyReleaseEvent(self, event):
        self.viewport.keyReleaseEvent(event)

    def changeEvent(self, event):
        if event.type() == QEvent.ActivationChange:
            if not self.isActiveWindow():
                self.viewport.release_modifiers()
            else:
                self._sync_pc_clipboard_on_interact()
        super().changeEvent(event)

    def focusOutEvent(self, event):
        self.viewport.release_modifiers()
        super().focusOutEvent(event)

    def _schedule_status_reset(self, ms: int = 12000):
        if hasattr(self, "_status_reset_timer"):
            self._status_reset_timer.start(ms)

    def start_auto_update(self, manual: bool = False):
        if DIAGNOSTIC_BUILD and not manual:
            diag("updater.skipped", reason="keep_diagnostic_build")
            return
        if self._closing:
            return
        if self._update_worker and self._update_worker.isRunning():
            return
        if not manual and not getattr(sys, "frozen", False):
            return
        if manual:
            self.add_log("[Update] Đang kiểm tra bản cập nhật mới trên GitHub...")
        w = AutoUpdateWorker(manual=manual, parent=self)
        w.status_signal.connect(lambda msg: (self.add_log(f"[Update] {msg}"), self._set_progress_visible(True, "Cập nhật... %p%")))
        w.progress_signal.connect(self.progress.setValue)
        w.ready_to_apply.connect(self._apply_pending_update)
        w.finished_info.connect(self._on_update_finished_info)
        self._update_worker = w
        w.start()

    def _on_update_finished_info(self, ok: bool, msg: str):
        self._set_progress_visible(False)
        self.add_log(f"[Update] {msg}")
        self.status_lbl.setStyleSheet(
            "color: #3fb950; font-size: 11px; font-weight: 600;" if ok else "color: #f59e0b; font-size: 11px; font-weight: 600;"
        )
        self._schedule_status_reset(10000)

    def _apply_pending_update(self, bat_path: str, stage_root: str):
        """Launch detached updater script and quit cleanly so the new build replaces the running .exe."""
        if not getattr(sys, "frozen", False):
            return
        exe_path = str(Path(sys.executable).resolve())
        dst_dir = str(Path(sys.executable).resolve().parent)
        self.add_log("[Update] Đã tải xong bản mới — đang tự khởi động lại để cập nhật...")
        self._closing = True
        for _cleanup in (
            self._remember_window_geometry,
            self._unregister_global_hotkeys,
            self._capcut_watcher.stop_listening,
            self.viewport.disconnect_vnc,
            self._clear_usb_forwarders,
        ):
            try:
                _cleanup()
            except Exception:
                pass
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        try:
            subprocess.Popen(
                ["cmd.exe", "/c", bat_path, str(os.getpid()), stage_root, dst_dir, exe_path],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
                close_fds=True,
            )
        except Exception as e:
            self._closing = False
            self._set_progress_visible(False)
            self.add_log(f"[Update] Không chạy được script cập nhật: {e}")
            return
        QApplication.quit()
        QTimer.singleShot(800, lambda: os._exit(0))

    def _reset_status_to_dot(self):
        if self._closing or not hasattr(self, "status_lbl"):
            return
        if hasattr(self, "viewport") and self.viewport.is_connected():
            dev = self.current_device()
            is_usb = bool(dev and dev.get("mode") == "usb")
            tag = "USB siêu tốc" if is_usb else (dev.get("ip", "") if dev else "")
            self.status_lbl.setText("●")
            self.status_lbl.setToolTip(f"Đã kết nối ({tag}) — Full bàn phím & kéo thả ảnh/video")
            self.status_lbl.setStyleSheet("color: #3fb950; font-size: 11px; font-weight: 700;")

    def add_log(self, msg: str):
        self.logs.append(msg)
        self.status_lbl.setText(msg[:90])
        if hasattr(self, "viewport") and self.viewport.is_connected():
            self._schedule_status_reset(12000)

    def _clear_usb_forwarders(self):
        diag("viewer.usb_forwarders_clear", viewer=self._diagnostic_session,
             active_device_id=self.active_usb_device_id, kinds=list(self.usb_forwarders))
        for fw in self.usb_forwarders.values():
            fw.close()
        self.usb_forwarders.clear()
        self.active_usb_device_id = None

    def _ensure_usb_forwarders(self, device_id: int, udid: str | None = None):
        if self.active_usb_device_id == device_id and "vnc" in self.usb_forwarders and "media" in self.usb_forwarders:
            return
        self._clear_usb_forwarders()
        diag("viewer.usb_forwarders_create", viewer=self._diagnostic_session, device_id=device_id,
             device_tag=device_tag(udid), vnc_port=self.vnc_port, media_port=self.media_port)
        self.usb_forwarders["vnc"] = USBPortForwarder(device_id, self.vnc_port, rfb_fix_ctrl=False, udid=udid)
        self.usb_forwarders["media"] = USBPortForwarder(device_id, self.media_port, udid=udid)
        self.active_usb_device_id = device_id

    def current_device(self) -> dict | None:
        idx = self.dev_combo.currentIndex()
        if idx >= 0:
            data = self.dev_combo.itemData(idx)
            if isinstance(data, dict):
                return data
        return None

    def resolve_endpoint(self, kind: str) -> tuple[str, int, bool]:
        dev = self.current_device()
        if not dev:
            return ("", 0, False)
        if dev["mode"] == "usb" and dev.get("device_id") is not None:
            self._ensure_usb_forwarders(dev["device_id"], dev.get("udid"))
            return ("127.0.0.1", self.usb_forwarders[kind].local_port, True)
        port = self.vnc_port if kind == "vnc" else self.media_port
        return (dev["ip"], port, False)

    def media_base_url(self) -> str:
        h, p, _ = self.resolve_endpoint("media")
        return f"http://{h}:{p}"

    def _on_mode_changed(self, _idx: int):
        new_mode = self.mode_combo.currentData()
        self._record_diagnostic("user.mode_selected", selected_mode=new_mode)
        if new_mode == self._conn_mode:
            return
        self._conn_mode = new_mode
        self._save_config()
        self._locked_device = None
        self._kill_vnc_proc()
        self._clear_usb_forwarders()
        self.scan_devices()

    def _launch_fakeremote_app_usb(self, udid: str | None = None) -> tuple[bool, str]:
        """Launch fakeRemote (com.fakeremote.app) on iPhone via USB DVT so its background daemon restarts."""
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        base_args = ["--udid", udid] if udid else []
        bundles = ("com.fakeremote.app", "com.82flex.trollvnc")

        def _try_launch() -> tuple[bool, str]:
            last_err = ""
            for bid in bundles:
                cmd = ["pymobiledevice3", "developer", "dvt", "launch", bid, *base_args]
                try:
                    r = subprocess.run(cmd, capture_output=True, text=True, timeout=8, creationflags=creationflags)
                    out = (r.stdout or "") + "\n" + (r.stderr or "")
                    if r.returncode == 0 and "pid" in out.lower():
                        return True, bid
                    last_err = out.strip()
                except FileNotFoundError:
                    return False, "NO_PMD3"
                except Exception as e:
                    last_err = str(e)
            return False, last_err

        ok, msg = _try_launch()
        if ok or msg == "NO_PMD3":
            return ok, msg

        # If DeveloperDiskImage wasn't mounted yet (e.g. after reboot), auto-mount once and retry
        if any(k in msg.lower() for k in ("developer", "mount", "invalidservice", "invalid_service")):
            try:
                subprocess.run(
                    ["pymobiledevice3", "mounter", "auto-mount", *base_args],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    creationflags=creationflags,
                )
                return _try_launch()
            except Exception:
                pass
        return False, msg

    def reload_connection(self, force_launch_app: bool = False):
        """Cleanly reconnect; if disconnected or stalled at 0 FPS (or right-clicked), wake fakeRemote on iPhone first."""
        self._record_diagnostic("user.reload_connection", force_launch_app=force_launch_app)
        self._reconnect_probe_id = None
        was_connected = self.viewport.is_connected() and self.viewport.has_frame()
        dev = self._locked_device or self.current_device()
        udid = (dev.get("udid") or None) if (dev and dev.get("mode") == "usb") else None

        # Check if we should wake/relaunch fakeRemote on iPhone over USB
        need_wake = force_launch_app or (not was_connected)
        if not need_wake and dev and dev.get("mode") == "usb" and dev.get("device_id"):
            # Even if viewport thinks it's connected, check if port 5910 is dead
            try:
                _ps = usbmux_connect_device(int(dev["device_id"]), self.media_port, timeout=0.5)
                if _ps is None:
                    need_wake = True
                else:
                    _ps.close()
            except Exception as exc:
                diag_exception("reconnect.wake_probe_failed", exc)
                need_wake = True

        self.viewport.disconnect_vnc()
        self._clear_usb_forwarders()
        self._force_reconnect_on_scan = True

        if need_wake:
            # Verify there is at least one USB device attached before attempting DVT launch
            usb_devs = []
            try:
                usb_devs = usbmux_list_usb_devices()
            except Exception:
                usb_devs = []
            if usb_devs:
                if not udid:
                    udid = usb_devs[0].get("udid")
                self.scan_btn.setEnabled(False)
                self.status_lbl.setText("Đang bật lại app fakeRemote trên iPhone...")
                self.status_lbl.setStyleSheet("color: #38bdf8; font-size: 11px; font-weight: 600;")

                def _wake_bg():
                    diag("reconnect.wake_begin", device_tag=device_tag(udid))
                    ok, _info = self._launch_fakeremote_app_usb(udid)
                    diag("reconnect.wake_result", ok=ok, device_tag=device_tag(udid))
                    if ok:
                        time.sleep(1.8)
                    self.wake_scan_ready.emit()

                threading.Thread(target=_wake_bg, daemon=True).start()
                return

        self.scan_devices()

    def scan_devices(self):
        if self.scan_worker and self.scan_worker.isRunning():
            self._record_diagnostic("scan.skipped", reason="already_running")
            return
        self._reconnect_probe_id = None
        self._usb_missing_count = 0
        self._record_diagnostic("scan.requested")
        self.scan_btn.setEnabled(False)
        mode_lbl = "USB" if self._conn_mode == "usb" else "Wi-Fi"
        self.status_lbl.setText(f"Đang quét {mode_lbl}...")
        self.scan_worker = ScanDevicesWorker(self.vnc_port, self.media_port, mode=self._conn_mode)
        self.scan_worker.found_signal.connect(self._on_scan_done)
        self.scan_worker.start()

    def _on_scan_done(self, devices: list):
        self._record_diagnostic("scan.result", found=[_diagnostic_device(d) for d in devices])
        self.scan_btn.setEnabled(True)
        force_reconn = self._force_reconnect_on_scan
        self._force_reconnect_on_scan = False
        prev_key = self._locked_device.get("key") if self._locked_device else None
        self.dev_combo.clear()
        mode_lbl = "USB" if self._conn_mode == "usb" else "Wi-Fi"
        if not devices:
            self.status_lbl.setText(f"Không thấy iPhone qua {mode_lbl}")
            self.status_lbl.setStyleSheet("color: #f59e0b; font-size: 11px; font-weight: 600;")
            return

        # If already locked to a specific device, NEVER jump to another device!
        matched_idx = -1
        for i, d in enumerate(devices):
            self.dev_combo.addItem(d["label"], d)
            if prev_key and d.get("key") == prev_key:
                matched_idx = i

        if prev_key:
            if matched_idx >= 0:
                self.dev_combo.setCurrentIndex(matched_idx)
                changed_id = devices[matched_idx].get("device_id") != self._locked_device.get("device_id")
                self._locked_device = devices[matched_idx]
                if force_reconn or changed_id or not self.viewport.is_connected():
                    self._connect_selected_device()
            else:
                # QComboBox selects the first row when populated, even if it is a different phone.
                self.dev_combo.setCurrentIndex(-1)
                self.status_lbl.setText("Đang chờ iPhone đã chọn kết nối lại...")
                self.status_lbl.setStyleSheet("color: #f59e0b; font-size: 11px; font-weight: 600;")
            return

        best_idx = 0
        for i, d in enumerate(devices):
            if d.get("media"):
                best_idx = i
                break
        self.dev_combo.setCurrentIndex(best_idx)
        self._locked_device = devices[best_idx]
        self._connect_selected_device()

    def _on_device_chosen(self, _idx: int):
        self._record_diagnostic("user.device_selected", selected_index=_idx)
        dev = self.current_device()
        if dev:
            self._locked_device = dev
            self.viewport.disconnect_vnc()
            self._clear_usb_forwarders()
            self._connect_selected_device()

    def _check_auto_reconnect(self):
        """Check the selected phone off the UI thread, including while video still looks connected."""
        if self._closing or not self._locked_device or self._reconnect_probe_id or self._force_reconnect_on_scan:
            diag("reconnect.skipped", reason="closing_no_target_busy_or_scanning")
            return
        if self.scan_worker and self.scan_worker.isRunning():
            diag("reconnect.skipped", reason="scan_worker_running")
            return
        locked = dict(self._locked_device)
        if locked.get("mode") != self._conn_mode:
            diag("reconnect.skipped", reason="mode_mismatch")
            return
        connected = self.viewport.is_connected() and self.current_device() is not None
        if connected and locked["mode"] != "usb":
            diag("reconnect.skipped", reason="wifi_connected")
            return

        probe_id = new_session_id("reconnect")
        self._reconnect_probe_id = probe_id
        vnc_port, media_port = self.vnc_port, self.media_port
        diag("reconnect.probe_begin", probe_id=probe_id, connected=connected, mode=locked["mode"],
             device_id=locked.get("device_id"), device_tag=device_tag(locked.get("udid")))

        def _probe():
            outcome = "unavailable"
            try:
                if locked["mode"] == "usb":
                    udid = locked.get("udid")
                    match = next((u for u in usbmux_list_usb_devices() if udid and u.get("udid") == udid), None)
                    if not match or match.get("device_id") is None:
                        outcome = "missing"
                        return
                    if connected and match["device_id"] == locked.get("device_id"):
                        outcome = "unchanged"
                        return
                    locked["device_id"] = match["device_id"]
                    # A modern phone may already serve H.264 via /api/ping before VNC is available.
                    port = vnc_port
                    try:
                        sock = usbmux_connect_device(locked["device_id"], port, timeout=1.2)
                    except OSError:
                        if not locked.get("media"):
                            raise
                        port = media_port
                        sock = usbmux_connect_device(locked["device_id"], port, timeout=1.2)
                    sock.close()
                    diag("reconnect.probe_ready", probe_id=probe_id, device_id=locked["device_id"],
                         device_tag=device_tag(udid), port=port, mode="usb")
                    outcome = "ready"
                elif locked.get("ip"):
                    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                        sock.settimeout(1.0)
                        result = sock.connect_ex((locked["ip"], vnc_port))
                        diag("reconnect.tcp_probe_result", probe_id=probe_id, result=result, port=vnc_port)
                        if result == 0:
                            outcome = "ready"
            except Exception as exc:
                diag_exception("reconnect.probe_failed", exc, probe_id=probe_id)
            finally:
                diag("reconnect.probe_end", probe_id=probe_id, outcome=outcome)
                if not self._closing:
                    self.reconnect_checked.emit(probe_id, outcome, locked)

        threading.Thread(target=_probe, name="fakeRemote-reconnect", daemon=True).start()

    def _on_reconnect_checked(self, probe_id: str, outcome: str, dev: dict):
        # Manual selection, refresh or a newer connection invalidates any queued result.
        if self._reconnect_probe_id != probe_id:
            diag("reconnect.result_ignored", probe_id=probe_id, reason="superseded")
            return
        self._reconnect_probe_id = None
        if (self._closing or not self._locked_device or self._force_reconnect_on_scan
                or dev.get("mode") != self._conn_mode or self._locked_device.get("key") != dev.get("key")):
            self._record_diagnostic("reconnect.result_ignored", candidate=_diagnostic_device(dev))
            return
        if outcome == "missing":
            self._usb_missing_count += 1
            diag("reconnect.target_not_found", probe_id=probe_id, consecutive=self._usb_missing_count,
                 device_tag=device_tag(dev.get("udid")))
            # Do not tear down a healthy session for a single transient empty ListDevices response.
            if self._usb_missing_count == 2:
                self._record_diagnostic("reconnect.usb_lost", probe_id=probe_id)
                self.dev_combo.setCurrentIndex(-1)
                self.viewport.disconnect_vnc()
                self._clear_usb_forwarders()
                self._on_vnc_disconnected("usb_target_missing")
                self.status_lbl.setText("Đang chờ iPhone qua USB...")
                self.status_lbl.setToolTip("Chưa thấy iPhone đã chọn qua USB. Sẽ tự kết nối khi máy trở lại.")
            return

        self._usb_missing_count = 0
        if outcome == "unchanged":
            diag("reconnect.skipped", reason="viewport_reports_connected_same_usb_id", probe_id=probe_id)
            return
        if outcome != "ready":
            self.status_lbl.setText("Đang chờ fakeRemote trên iPhone...")
            self.status_lbl.setStyleSheet("color: #f59e0b; font-size: 11px; font-weight: 600;")
            return
        if (self.viewport.is_connected() and self.current_device() is not None
                and self._locked_device.get("device_id") == dev.get("device_id")):
            diag("reconnect.result_ignored", probe_id=probe_id, reason="already_connected")
            return
        self._record_diagnostic("reconnect.applying", probe_id=probe_id, candidate=_diagnostic_device(dev))
        self._locked_device = dev
        for i in range(self.dev_combo.count()):
            item_dev = self.dev_combo.itemData(i)
            if isinstance(item_dev, dict) and item_dev.get("key") == dev.get("key"):
                self.dev_combo.setItemData(i, dev)
                break
        else:
            # An empty scan cleared the dropdown, but the lock still identifies the phone.
            i = self.dev_combo.count()
            self.dev_combo.addItem(dev["label"], dev)
            diag("reconnect.selection_restored", probe_id=probe_id, device_id=dev.get("device_id"))
        self.dev_combo.setCurrentIndex(i)
        self.viewport.disconnect_vnc()
        self._clear_usb_forwarders()
        self._connect_selected_device()

    def _kill_vnc_proc(self):
        self.viewport.disconnect_vnc()

    def _on_vnc_fb_resized(self, w: int, h: int):
        if w > 0 and h > 0:
            ratio = w / h
            if 0.3 < ratio < 3.0:
                self._phone_aspect = ratio
                # Only auto-snap on very first launch before the user has saved their preferred window size
                if self._saved_win_size is None:
                    _, min_h = self._min_viewport_size()
                    target_h = max(self._saved_vp_h, min_h) if self._saved_vp_h > 0 else min_h
                    self._snap_window_to_aspect(target_h)

    def _on_vnc_connected(self, w: int, h: int):
        self._record_diagnostic("viewer.connected_callback", width=w, height=h)
        if w > 0 and h > 0:
            self._on_vnc_fb_resized(w, h)
        dev = self.current_device()
        is_usb = bool(dev and dev.get("mode") == "usb")
        dev_label = (dev.get("label") or "") if dev else ""
        h264_tag = " H.264" if self.viewport.is_h264_mode() else ""
        tag = f"USB{h264_tag} siêu tốc" if is_usb else (f"Wi-Fi{h264_tag} {dev.get('ip', '')}" if dev else "")
        short_tag = f"USB{h264_tag or ' OK'}" if is_usb else f"Wi-Fi{h264_tag} {dev.get('ip', '') if dev else ''}"
        self.setWindowTitle(f"fakeRemote — {dev_label}" if dev_label else f"fakeRemote ({tag})")
        if dev and dev.get("udid"):
            self.dev_combo.setToolTip(f"{dev_label}\nUDID: {dev.get('udid')}")
        elif dev and dev.get("ip"):
            self.dev_combo.setToolTip(f"{dev_label}\nIP: {dev.get('ip')}")
        self.status_lbl.setText("●")
        self.status_lbl.setToolTip(f"Đã kết nối ({tag}) — Full bàn phím & kéo thả ảnh/video")
        self.status_lbl.setStyleSheet("color: #3fb950; font-size: 12px; font-weight: 700;")
        self.viewport.setFocus()
        with self._clip_lock:
            self._last_pushed_clip = ""
        self._poll_active_rrs()
        if self._upload_queue and not (self.worker and self.worker.isRunning()):
            QTimer.singleShot(300, self._drain_upload_queue)

    def _update_fps_badge(self):
        if self._closing or not hasattr(self, "fps_lbl"):
            return
        if not self.viewport.is_connected():
            self.fps_lbl.setText("—")
            self.fps_lbl.setStyleSheet("color: #64748b; font-size: 11px; font-weight: 600;")
            return
        frames, nbytes, dec_ms = self.viewport.consume_stats()
        preset_map = {3000: "SD", 6000: "HD", 12000: "Full HD", 20000: "Ultra HD"}
        preset_txt = preset_map.get(self.h264_bitrate_kbps, f"{self.h264_bitrate_kbps // 1000}M")
        if frames <= 0:
            self.fps_lbl.setText("0FPS·0ms")
            self._fps_color = "#64748b"
            px = self._fit_font_px(self.fps_lbl, "0FPS·0ms", bold=False)
            self.fps_lbl.setStyleSheet(f"color: #64748b; font-size: {px}px; font-weight: 600;")
            self.fps_lbl.setToolTip(
                f"Màn hình iPhone đang đứng yên (0 FPS — tiết kiệm pin & CPU)\n"
                f"Chế độ H.264: {preset_txt}"
            )
            return
        kb_per_frame = (nbytes / 1024.0) / frames
        mbps = (nbytes * 8.0) / 1_000_000.0
        avg_ms = dec_ms / frames
        color = "#3fb950" if frames >= 24 else ("#38bdf8" if frames >= 12 else "#94a3b8")
        if nbytes > 0:
            full_txt = f"{frames} FPS · {avg_ms:.0f}ms · {mbps:.1f}M"
            mid_txt = f"{frames}F·{avg_ms:.0f}ms·{mbps:.1f}M"
            short_txt = f"{frames}FPS·{avg_ms:.0f}ms"
            if self._fit_font_px(self.fps_lbl, full_txt, bold=True, min_px=8.5) > 8.5:
                txt = full_txt
            elif self._fit_font_px(self.fps_lbl, mid_txt, bold=True, min_px=8.0) > 8.0:
                txt = mid_txt
            else:
                txt = short_txt
        else:
            txt = f"{frames} FPS"
        self.fps_lbl.setText(txt)
        self._fps_color = color
        px = self._fit_font_px(self.fps_lbl, txt, bold=True)
        self.fps_lbl.setStyleSheet(f"color: {color}; font-size: {px}px; font-weight: 700;")
        self.fps_lbl.setToolTip(
            f"Tốc độ khung hình: {frames} FPS | Chế độ: {preset_txt}\n"
            f"Độ trễ nhận + giải mã: {avg_ms:.1f} ms/frame\n"
            f"Lưu lượng thực tế: {mbps:.2f} Mbps ({kb_per_frame:.0f} KB/frame)"
        )

    def _on_vnc_disconnected(self, _reason: str):
        self._record_diagnostic("viewer.disconnected_callback", reason=_reason)
        if self._closing:
            return
        if hasattr(self, "fps_lbl"):
            self.fps_lbl.setText("—")
            self.fps_lbl.setStyleSheet("color: #64748b; font-size: 11px; font-weight: 600;")
        self.status_lbl.setText("● Đang nối...")
        self.status_lbl.setToolTip("Mất kết nối — đang chờ tự nối lại...")
        self.status_lbl.setStyleSheet("color: #f59e0b; font-size: 11px; font-weight: 600;")
        self._apply_rrs_label("—", "#64748b", "Chưa kết nối iPhone")
        self._apply_fake_info_label("—", "#64748b", "Chưa kết nối iPhone")
        self._apply_vpn_badge("", "#64748b", "", False)

    @staticmethod
    def _short_city_code(city: str, region: str = "") -> str:
        c = (city or "").strip()
        if not c:
            return (region or "").strip().upper()[:3]
        known = {
            "los angeles": "LA", "new york": "NY", "san jose": "SJ", "san francisco": "SF",
            "dallas": "DAL", "miami": "MIA", "chicago": "CHI", "seattle": "SEA",
            "atlanta": "ATL", "washington": "DC", "new jersey": "NJ", "las vegas": "LV",
            "phoenix": "PHX", "houston": "HOU", "denver": "DEN", "boston": "BOS",
            "ashburn": "ASH", "silicon valley": "SV", "tokyo": "TYO", "osaka": "OSA",
            "singapore": "SG", "hong kong": "HK", "london": "LON", "frankfurt": "FRA",
            "paris": "PAR", "amsterdam": "AMS", "toronto": "TOR", "sydney": "SYD",
            "seoul": "SEL", "taipei": "TPE", "ho chi minh": "HCM", "ho chi minh city": "HCM",
            "hanoi": "HAN", "ha noi": "HAN",
        }
        low = c.lower()
        if low in known:
            return known[low]
        words = [w for w in c.replace("-", " ").split() if w and w[0].isalnum()]
        if len(words) >= 2:
            return "".join(w[0].upper() for w in words[:3])
        return c[:3].upper()

    def _apply_vpn_badge(self, text: str, color: str, tooltip: str, visible: bool):
        if not hasattr(self, "vpn_btn"):
            return
        if not visible or not text:
            self._vpn_color = "#64748b"
            self.vpn_icon_lbl.setText("🛡️")
            self.vpn_loc_lbl.setText("—")
            self.vpn_ip_lbl.setText("")
            self.vpn_ip_lbl.hide()
            self.vpn_btn.setToolTip(tooltip or "Cập nhật fakeRemote v2.0.4 trên iPhone để hiện vị trí VPN")
            self._apply_all_status_fonts()
            return
        parts = text.split("|", 2)
        if len(parts) == 3:
            icon_txt, loc_txt, ip_txt = parts[0], parts[1], parts[2]
        else:
            icon_txt, loc_txt, ip_txt = "🛡️", text.replace("🛡️", "").strip(), ""
        self._vpn_color = color
        self.vpn_icon_lbl.setText(icon_txt or "🛡️")
        self.vpn_loc_lbl.setText(loc_txt or "—")
        if ip_txt:
            self.vpn_ip_lbl.setText(ip_txt)
            self.vpn_ip_lbl.show()
        else:
            self.vpn_ip_lbl.setText("")
            self.vpn_ip_lbl.hide()
        self.vpn_btn.setToolTip(tooltip)
        self._apply_all_status_fonts()

    def _apply_rrs_label(self, text: str, color: str, tooltip: str):
        if not hasattr(self, "rrs_lbl"):
            return
        self._rrs_color = color
        self._rrs_raw_text = text
        self.rrs_lbl.setText(text)
        self.rrs_lbl.setToolTip(tooltip)
        px = self._fit_font_px(self.rrs_lbl, text, bold=False, min_px=6.5)
        self.rrs_lbl.setStyleSheet(f"color: {color}; font-size: {px}px; font-weight: 600;")

    def _apply_fake_info_label(self, text: str, color: str, tooltip: str):
        if not hasattr(self, "fake_model_lbl"):
            return
        self._fake_info_color = color
        if "|" in text:
            m_txt, ios_txt = text.split("|", 1)
            m_txt, ios_txt = m_txt.strip(), ios_txt.strip()
        else:
            m_txt, ios_txt = text.strip(), ""
        self.fake_model_lbl.setText(m_txt or "—")
        if ios_txt:
            self.fake_ios_lbl.setText(ios_txt)
            self.fake_ios_lbl.show()
        else:
            self.fake_ios_lbl.setText("")
            self.fake_ios_lbl.hide()
        self.fake_info_box.setToolTip(tooltip)
        self._apply_all_status_fonts()

    def _poll_active_rrs(self, force_vpn: bool = False):
        if self._closing or self._rrs_poll_busy:
            return
        host, port, _ = self.resolve_endpoint("media")
        if not host or not port:
            return
        url = f"http://{host}:{port}/api/rrs" + ("?refresh_vpn=1" if force_vpn else "")
        if force_vpn:
            self._apply_vpn_badge("🛡️|...|Checking...", "#94a3b8", "Đang kiểm tra lại IP/VPN trên iPhone...", True)
        self._rrs_poll_busy = True

        def _worker():
            try:
                r = _diagnostic_get(url, timeout=1.5)
                if r.status_code == 200:
                    data = r.json()
                    vpn_state = (data.get("vpnOn"), device_tag(data.get("vpnIfIp")),
                                 device_tag(data.get("vpnIp")), data.get("vpnCountryCode"))
                    if vpn_state != self._diagnostic_vpn_state:
                        diag("vpn.status_changed", viewer=self._diagnostic_session,
                             attempt=self._diagnostic_attempt, vpn_on=vpn_state[0],
                             interface_ip_tag=vpn_state[1], public_ip_tag=vpn_state[2],
                             country_code=vpn_state[3], forced_refresh=force_vpn)
                        self._diagnostic_vpn_state = vpn_state
                    rrs_name = str(data.get("rrsName") or "").strip()
                    rrs_id = str(data.get("rrsId") or "").strip()
                    disp = str(data.get("display") or "").strip()
                    rrs_key = f"{rrs_id}|{disp}"
                    rrs_state = device_tag(rrs_key)
                    if rrs_state != self._diagnostic_rrs_state:
                        diag("rrs.status_changed", viewer=self._diagnostic_session, rrs_tag=rrs_state,
                             has_rrs=bool(rrs_id or disp))
                        self._diagnostic_rrs_state = rrs_state
                    if rrs_key != self._last_seen_rrs_key:
                        self._last_seen_rrs_key = rrs_key
                        with self._clip_lock:
                            self._last_pushed_clip = ""
                    if disp:
                        tip = f"Đang chạy RRS: {rrs_name} ({rrs_id})" if (rrs_name and rrs_id) else f"Đang chạy RRS: {disp}"
                        self.rrs_updated.emit(f"🟢 {disp}", "#34d399", tip)
                    else:
                        self.rrs_updated.emit("⚪ Máy mới", "#94a3b8", "Đang chạy máy mới (chưa restore RRS)")

                    fake_sale = str(data.get("fakeSaleName") or "").strip()
                    fake_model = str(data.get("fakeModel") or "").strip()
                    fake_ver = str(data.get("fakeVersion") or "").strip()
                    if fake_sale or fake_model or fake_ver:
                        m_disp = fake_sale or fake_model
                        if m_disp.lower().startswith("iphone "):
                            m_disp = m_disp[7:].strip()
                        m_disp = m_disp.replace("Pro Max", "PM").replace("Pro", "P")
                        if m_disp and fake_ver:
                            fi_txt = f"{m_disp}|iOS {fake_ver}"
                        elif fake_ver:
                            fi_txt = f"iOS {fake_ver}"
                        else:
                            fi_txt = m_disp
                        fi_tip = (
                            f"Thông số máy đang Fake (FakeInfo):\n"
                            f"Model: {fake_sale or '—'} ({fake_model or '—'})\n"
                            f"iOS: {fake_ver or '—'}"
                        )
                        self.fake_info_updated.emit(fi_txt, "#93c5fd", fi_tip)
                    else:
                        self.fake_info_updated.emit("—", "#64748b", "Chưa có thông số FakeInfo (hoặc cần cập nhật fakeRemote trên iPhone)")

                    if "vpnOn" in data:
                        vpn_on = bool(data.get("vpnOn"))
                        cc = str(data.get("vpnCountryCode") or "").strip().upper()
                        country = str(data.get("vpnCountry") or "").strip()
                        region = str(data.get("vpnRegion") or "").strip()
                        city = str(data.get("vpnCity") or "").strip()
                        pub_ip = str(data.get("vpnIp") or "").strip()
                        isp = str(data.get("vpnIsp") or "").strip()
                        city_code = self._short_city_code(city, region)
                        if vpn_on:
                            loc_short = f"{cc}-{city_code}" if (cc and city_code and city_code != cc) else (cc or "VPN")
                            v_txt = f"🛡️|{loc_short}|{pub_ip}"
                            v_col = "#38bdf8"
                            v_tip = (
                                f"VPN: ĐANG BẬT\n"
                                f"Vị trí: {city or '—'}, {country or cc or '—'}\n"
                                f"IP: {pub_ip or 'Đang lấy...'}\n"
                                f"ISP: {isp or '—'}\n"
                                f"(Bấm vào để Check IP lại ngay)"
                            )
                        else:
                            loc_short = f"{cc}-{city_code}" if (cc and city_code and city_code != cc) else (cc or "")
                            nv_loc = "NoVPN" + (f" ({cc})" if cc else "")
                            v_txt = f"⚠️|{nv_loc}|{pub_ip}"
                            v_col = "#f59e0b"
                            v_tip = (
                                f"VPN: ĐANG TẮT (chú ý bật VPN trước khi vào TikTok!)\n"
                                f"IP hiện tại: {pub_ip or '—'} ({city or '—'}, {country or cc or '—'})\n"
                                f"(Bấm vào để Check IP lại ngay)"
                            )
                        self.vpn_updated.emit(v_txt, v_col, v_tip, True)
                    else:
                        self.vpn_updated.emit("", "#64748b", "", False)
                elif r.status_code == 404:
                    self.rrs_updated.emit(
                        "⚪ Cần update iPhone",
                        "#f59e0b",
                        "Cài bản fakeRemote.tipa mới trên iPhone để tự động hiện tên RRS đang chạy",
                    )
                    self.fake_info_updated.emit("—", "#64748b", "Cần cập nhật fakeRemote trên iPhone")
                    self.vpn_updated.emit("", "#64748b", "", False)
            except Exception as exc:
                diag_exception("rrs.poll_failed", exc, viewer=self._diagnostic_session, force_vpn=force_vpn)
            finally:
                self._rrs_poll_busy = False
                if force_vpn:
                    self.vpn_recheck_ready.emit()

        threading.Thread(target=_worker, name="fakeRemote-rrs-poll", daemon=True).start()

    def _connect_selected_device(self):
        self._reconnect_probe_id = None
        self._usb_missing_count = 0
        self._diagnostic_attempt = new_session_id("connect")
        self._record_diagnostic("connection.begin")
        dev = self.current_device()
        host, vnc_p, is_usb = self.resolve_endpoint("vnc")
        if not host or not dev:
            self._record_diagnostic("connection.aborted", reason="no_endpoint_or_device")
            return
        media_url = f"{self.media_base_url()}/api/albums"

        def _fetch_albums():
            try:
                r = _diagnostic_get(media_url, timeout=2)
                self.cached_albums = r.json().get("albums", [])
            except Exception as exc:
                diag_exception("connection.albums_failed", exc)

        threading.Thread(target=_fetch_albums, daemon=True).start()

        tag = "USB siêu tốc" if is_usb else host
        self.setWindowTitle(f"fakeRemote ({tag})")
        self.status_lbl.setText(f"Đang kết nối ({tag})...")
        self.status_lbl.setStyleSheet("color: #38bdf8; font-size: 11px; font-weight: 600;")

        # Probe /api/ping to auto-upgrade to H.264 VideoToolbox + Dedicated Input (5911/5912) when iPhone is v2.0.0+,
        # while seamlessly falling back to classic VNC (5901) for older .tipa devices!
        use_h264 = False
        input_port = 5911
        stream_port = 5912
        try:
            pr = _diagnostic_get(f"{self.media_base_url()}/api/ping", timeout=0.6)
            if pr.status_code == 200:
                pdata = pr.json()
                diag("connection.server_capabilities", attempt=self._diagnostic_attempt,
                     h264=pdata.get("h264") if isinstance(pdata, dict) else None,
                     input_port=pdata.get("inputPort") if isinstance(pdata, dict) else None,
                     stream_port=pdata.get("streamPort") if isinstance(pdata, dict) else None,
                     version=pdata.get("version") if isinstance(pdata, dict) else None)
                if isinstance(pdata, dict) and pdata.get("h264") is True:
                    use_h264 = True
                    input_port = int(pdata.get("inputPort") or 5911)
                    stream_port = int(pdata.get("streamPort") or 5912)
        except Exception as exc:
            diag_exception("connection.capability_probe_failed", exc, attempt=self._diagnostic_attempt)

        self._record_diagnostic("connection.transport_selected", use_h264=use_h264,
                                input_port=input_port, stream_port=stream_port, vnc_port=vnc_p,
                                bitrate_kbps=self.h264_bitrate_kbps)
        self.viewport.connect_to(
            host,
            vnc_p,
            is_usb=is_usb,
            use_h264=use_h264,
            usb_device_id=dev.get("device_id") if is_usb else None,
            usb_udid=dev.get("udid") if is_usb else None,
            input_port=input_port,
            stream_port=stream_port,
            bitrate_kbps=self.h264_bitrate_kbps,
        )

    def _update_capcut_btn(self):
        if not hasattr(self, "capcut_btn"):
            return
        self.capcut_btn.setChecked(self.capcut_auto_send)
        if self.capcut_auto_send and self._capcut_watcher.has_pending():
            self.capcut_btn.setStyleSheet(
                "QToolButton { background-color: #f59e0b; border: 1px solid #fbbf24; }"
                "QToolButton:hover { background-color: #fbbf24; }"
            )
            self.capcut_btn.setToolTip(
                f"CapCut đang xuất video...\nSẽ tự động bắn sang iPhone ngay khi đóng gói xong!\nThư mục: {self.capcut_watch_dir}"
            )
        elif self.capcut_auto_send:
            self.capcut_btn.setStyleSheet(
                "QToolButton { background-color: #10b981; border: 1px solid #34d399; }"
                "QToolButton:hover { background-color: #34d399; }"
            )
            self.capcut_btn.setToolTip(
                f"CapCut Auto-Send: ĐANG BẬT (ngủ 0% CPU khi chờ)\nThư mục: {self.capcut_watch_dir}\n(Bấm để tắt, đổi thư mục trong ⚙)"
            )
        else:
            self.capcut_btn.setStyleSheet("")
            self.capcut_btn.setToolTip(
                f"CapCut Auto-Send: ĐANG TẮT\nBấm để tự động bắn video CapCut xuất ra -> iPhone\nThư mục: {self.capcut_watch_dir}"
            )

    def toggle_capcut_auto_send(self):
        self.set_capcut_auto_send(not self.capcut_auto_send, save=True)

    def set_capcut_auto_send(self, enabled: bool, save: bool = True):
        if enabled:
            if not self.capcut_watch_dir or not os.path.isdir(self.capcut_watch_dir):
                picked = QFileDialog.getExistingDirectory(
                    self, "Chọn thư mục CapCut xuất video", _default_capcut_dir()
                )
                if not picked:
                    self.capcut_auto_send = False
                    self._update_capcut_btn()
                    return
                self.capcut_watch_dir = picked
            self.capcut_auto_send = True
            self._capcut_timer.stop()
            self._capcut_watcher.configure(self.capcut_watch_dir, self.capcut_include_subfolders)
            self._capcut_watcher.start_listening(self.capcut_fs_changed.emit)
            self.add_log(f"[CapCut] BẬT tự động gửi (0% CPU) — Chờ xuất tại: {self.capcut_watch_dir}")
            self.status_lbl.setStyleSheet("color: #34d399; font-size: 11px; font-weight: 600;")
        else:
            self.capcut_auto_send = False
            self._capcut_timer.stop()
            self._capcut_watcher.stop_listening()
            self._capcut_watcher.reset_baseline()
            self.add_log("[CapCut] Đã TẮT tự động gửi video.")
            self.status_lbl.setStyleSheet("color: #94a3b8; font-size: 11px;")
        self._update_capcut_btn()
        if save:
            self._save_config()

    def _on_capcut_fs_changed(self):
        if not self.capcut_auto_send:
            return
        self._poll_capcut_folder()

    def _poll_capcut_folder(self):
        if not self.capcut_auto_send:
            self._capcut_timer.stop()
            return
        rendering, ready = self._capcut_watcher.poll()
        if rendering or ready:
            diag("capcut.files_observed", rendering_count=len(rendering), ready_count=len(ready),
                 pending=self._capcut_watcher.has_pending())
        for p in rendering:
            name = Path(p).name
            self.add_log(f"[CapCut] Đang xuất {name}... chờ đóng gói xong để bắn sang iPhone")
            self.status_lbl.setStyleSheet("color: #f59e0b; font-size: 11px; font-weight: 600;")
        if ready:
            for p in ready:
                self.add_log(f"[CapCut] Đóng gói xong {Path(p).name} -> Đang bắn sang iPhone...")
            self.start_upload(ready, delete_after=self.capcut_delete_after_send, source_tag="CapCut")

        # Only run the 1s verification timer while a video is actively rendering; otherwise sleep at 0% CPU
        if self._capcut_watcher.has_pending():
            if not self._capcut_timer.isActive():
                self._capcut_timer.start(1000)
        else:
            if self._capcut_timer.isActive():
                self._capcut_timer.stop()
        self._update_capcut_btn()

    def start_qr_snip(self):
        self.viewport.release_modifiers()
        self.snip_overlay.start_snip()

    def _on_qr_snipped(self, tmp_path: str):
        self._temp_paste_files.add(tmp_path)
        self.add_log("[QR] Đã chụp vùng QR/Ảnh -> Đang bắn thẳng vào Album Ảnh iPhone...")
        self.start_upload([tmp_path], source_tag="QR")

    def capture_iphone_screen_to_clipboard(self, _pos=None):
        img = self.viewport.grab_iphone_image()
        if img is not None and not img.isNull():
            QApplication.clipboard().setImage(img)
            self.add_log("[QR] Đã chụp màn hình iPhone (Full HD) -> Copy vào Clipboard PC!")
            self.status_lbl.setStyleSheet("color: #34d399; font-size: 11px; font-weight: 600;")

    def pick_and_upload(self):
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "Chọn Ảnh / Video / File gửi lên iPhone",
            "",
            "Ảnh & Video (*.jpg *.jpeg *.png *.heic *.gif *.webp *.mp4 *.mov *.m4v *.mkv *.avi *.webm);;Tất cả (*.*)",
        )
        if files:
            self.start_upload(files)

    def _drain_upload_queue(self):
        if (self.worker and self.worker.isRunning()) or not self._upload_queue:
            return
        paths, delete_after, source_tag = self._upload_queue.pop(0)
        self.start_upload(paths, delete_after=delete_after, source_tag=source_tag)

    def start_upload(self, paths: list[str], delete_after: bool = False, source_tag: str = ""):
        valid = [p for p in paths if os.path.isfile(p)]
        diag("upload.requested", source=source_tag, requested_count=len(paths), valid_count=len(valid),
             delete_after=delete_after, queued_batches=len(self._upload_queue))
        if not valid:
            diag("upload.skipped_missing_files", level="WARNING", requested_count=len(paths), source=source_tag)
            return
        if self.worker and self.worker.isRunning():
            self._upload_queue.append((valid, delete_after, source_tag))
            self.add_log(f"[Hàng đợi] Đã xếp hàng {len(valid)} file (còn {len(self._upload_queue)} lượt chờ)")
            return
        host, port, is_usb = self.resolve_endpoint("media")
        if not host:
            self._upload_queue.append((valid, delete_after, source_tag))
            self.add_log("[Chờ iPhone] Chưa kết nối iPhone — sẽ tự gửi ngay khi kết nối lại!")
            self.status_lbl.setStyleSheet("color: #f59e0b; font-size: 11px; font-weight: 600;")
            return
        self._current_upload_delete_paths = list(valid) if delete_after else []
        self._current_upload_tag = source_tag
        self._set_progress_visible(True, f"[{source_tag}] %p%" if source_tag else "Đang gửi... %p%")
        self.worker = UploadWorker(
            host=host,
            port=port,
            file_paths=valid,
            target=self.upload_target,
            album=self.upload_album,
            auto_convert_video=self.auto_convert_video,
            via_usb=is_usb,
        )
        self.worker.log_signal.connect(self.add_log)
        self.worker.progress_signal.connect(self.progress.setValue)
        self.worker.done_signal.connect(self._on_upload_done)
        self.worker.start()

    def _set_progress_visible(self, visible: bool, fmt: str = "Đang gửi... %p%"):
        if visible:
            self.progress.setFormat(fmt)
            self.progress.setValue(0)
            self.status_lbl.hide()
            if hasattr(self, "fps_lbl"):
                self.fps_lbl.hide()
            self.progress.show()
        else:
            self.progress.hide()
            self.status_lbl.show()
            if hasattr(self, "fps_lbl"):
                self.fps_lbl.show()

    def _on_upload_done(self, ok: int, fail: int):
        pending_temp_files = sum(p in self._temp_paste_files
                                 for paths, _, _ in self._upload_queue for p in paths)
        diag("upload.batch_completed_ui", ok=ok, fail=fail, queued_batches=len(self._upload_queue),
             temporary_files=len(self._temp_paste_files), queued_temporary_files=pending_temp_files)
        if pending_temp_files:
            diag("upload.queued_temporary_cleanup_risk", level="WARNING", count=pending_temp_files)
        self._set_progress_visible(False)
        for tp_file in list(self._temp_paste_files):
            try:
                if os.path.exists(tp_file):
                    os.remove(tp_file)
            except OSError:
                pass
            self._temp_paste_files.discard(tp_file)
        if fail == 0 and self._current_upload_delete_paths:
            for p in self._current_upload_delete_paths:
                try:
                    if os.path.exists(p):
                        os.remove(p)
                except OSError:
                    pass
        self._current_upload_delete_paths = []
        prefix = f"[{self._current_upload_tag}] " if self._current_upload_tag else ""
        self._current_upload_tag = ""
        if fail == 0:
            self.status_lbl.setText(f"✓ {prefix}Đã gửi {ok} mục")
            self.status_lbl.setToolTip(f"{prefix}Đã gửi xong {ok} mục vào iPhone (Album: {self.upload_album or 'Gần đây'})")
            self.status_lbl.setStyleSheet("color: #3fb950; font-size: 11px; font-weight: 600;")
            self._schedule_status_reset(12000)
        else:
            err_vi = getattr(self.worker, "last_error_vi", "") if self.worker else ""
            if err_vi:
                self.status_lbl.setText(f"✕ {prefix}{err_vi}")
                self.status_lbl.setToolTip(err_vi)
            else:
                self.status_lbl.setText(f"✕ {prefix}{ok} xong, {fail} lỗi")
                self.status_lbl.setToolTip("Xem ⚙ → Nhật ký để biết chi tiết lỗi")
            self.status_lbl.setStyleSheet("color: #f85149; font-size: 11px; font-weight: 600;")
            self._schedule_status_reset(18000)
        if self._upload_queue:
            QTimer.singleShot(150, self._drain_upload_queue)

    def start_download(self, url: str, dest: str):
        if self.worker and self.worker.isRunning():
            return
        self._set_progress_visible(True, "Đang tải... %p%")
        self.worker = DownloadWorker(url, dest)
        self.worker.log_signal.connect(self.add_log)
        self.worker.progress_signal.connect(self.progress.setValue)
        self.worker.done_signal.connect(lambda ok, info: (self._set_progress_visible(False), self.add_log(info)))
        self.worker.start()

    def toggle_syslog_watcher(self):
        if self.log_btn.isChecked():
            self._start_syslog_watcher()
        else:
            self._stop_syslog_watcher()

    def _start_syslog_watcher(self):
        self._stop_syslog_watcher(keep_checked=True)
        dev = self.current_device() or self._locked_device
        udid = dev.get("udid") if isinstance(dev, dict) else None
        self._syslog_watcher = SyslogFakeWatcher(udid=udid, parent=self)
        self._syslog_watcher.log_line.connect(self._on_syslog_line)
        self._syslog_watcher.status_badge.connect(self._on_syslog_badge)
        self._syslog_watcher.start()
        self.fake_badge.show()
        self._on_syslog_badge("LOG: INIT", "#38bdf8")

    def _stop_syslog_watcher(self, keep_checked: bool = False):
        if self._syslog_watcher is not None:
            self._syslog_watcher.stop()
            self._syslog_watcher.wait(1500)
            self._syslog_watcher = None
        if not keep_checked:
            if hasattr(self, "log_btn"):
                self.log_btn.setChecked(False)
            if hasattr(self, "fake_badge"):
                self.fake_badge.hide()

    def _on_syslog_line(self, line: str):
        self.logs.append(f"[SYSLOG] {line}")
        if self._syslog_dialog is not None:
            self._syslog_dialog.append_line(line)

    def _on_syslog_badge(self, text: str, color: str):
        self.fake_badge.setText(text)
        self.fake_badge.setStyleSheet(
            f"QPushButton {{ background-color: #161f30; color: {color}; border: 1px solid {color}; "
            f"border-radius: 4px; padding: 0px 6px; font-size: 10px; font-weight: 700; }}"
            f"QPushButton:hover {{ background-color: #1e293b; }}"
        )

    def open_syslog_dialog(self):
        if self._syslog_dialog is None:
            self._syslog_dialog = SyslogPopupDialog(self)
            for l in self.logs[-200:]:
                if l.startswith("[SYSLOG] "):
                    self._syslog_dialog.append_line(l[9:])
        self._syslog_dialog.show()
        self._syslog_dialog.raise_()
        self._syslog_dialog.activateWindow()

    def open_setup(self):
        self.viewport.release_modifiers()
        self._unregister_global_hotkeys()
        try:
            dlg = SetupDialog(self)
            dlg.exec()
        finally:
            self._register_global_hotkeys()

    def closeEvent(self, event):
        self._record_diagnostic("viewer.close_requested")
        self._diagnostic_timer.stop()
        self._unregister_global_hotkeys()
        self._remember_window_geometry()
        self._closing = True
        if hasattr(self, "_win_clip_timer"):
            self._win_clip_timer.stop()
        self._clip_pull_timer.stop()
        if hasattr(self, "_fps_timer"):
            self._fps_timer.stop()
        self._reconnect_timer.stop()
        self._capcut_timer.stop()
        self._capcut_watcher.stop_listening()
        self.viewport.release_modifiers()
        self.viewport.disconnect_vnc()
        if hasattr(self, "snip_overlay"):
            self.snip_overlay.close()
        self._stop_syslog_watcher()
        if self._syslog_dialog is not None:
            self._syslog_dialog.close()
        self._clear_usb_forwarders()
        if getattr(self, "_hi_res_timer", False) and winmm is not None:
            try:
                winmm.timeEndPeriod(1)
            except Exception:
                pass
            self._hi_res_timer = False
        super().closeEvent(event)


def main():
    diag("app.start", windows_version=WINDOWS_VERSION, python=sys.version.split()[0], platform=platform.platform(),
         frozen=bool(getattr(sys, "frozen", False)), diagnostic_build=DIAGNOSTIC_BUILD,
         diagnostic_revision=DIAGNOSTIC_REVISION,
         requests_version=requests.__version__)
    previous_qt_handler = None

    def qt_message_handler(message_type, context, message):
        diag("qt.message", level="ERROR" if int(message_type) in (2, 3) else "WARNING",
             message_type=str(message_type), message=message,
             source=Path(context.file).name if context.file else None, line=context.line)
        if int(message_type) == 3:
            flush_diagnostics()
        if previous_qt_handler is not None:
            previous_qt_handler(message_type, context, message)

    if DIAGNOSTICS_ACTIVE:
        previous_qt_handler = qInstallMessageHandler(qt_message_handler)
    app = QApplication(sys.argv)
    app.setApplicationVersion(WINDOWS_VERSION)
    try:
        if "--diagnostic-self-test" in sys.argv:
            from PySide6.QtCore import qWarning
            qWarning("fakeRemote diagnostic Qt handler self-test")
            viewport = NativeVNCViewport()
            diag("app.self_test_passed", viewport=viewport.diagnostic_snapshot())
            viewport.disconnect_vnc()
            return
        win = FakeRemoteViewer()
        win.show()
        result = app.exec()
        diag("app.exit", code=result)
    except BaseException as exc:
        diag_exception("app.fatal", exc)
        raise
    finally:
        if DIAGNOSTICS_ACTIVE:
            qInstallMessageHandler(previous_qt_handler)
        shutdown_diagnostics()
    sys.exit(result)


if __name__ == "__main__":
    main()
