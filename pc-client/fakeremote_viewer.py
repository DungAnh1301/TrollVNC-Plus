import os
import sys
import json
import time
import queue
import struct
import socket
import ctypes
import tempfile
import threading
import ctypes.wintypes as wt
import subprocess
import urllib.parse
from pathlib import Path

import requests
from PySide6.QtCore import Qt, QEvent, QTimer, QPoint, QRect, QSize, Signal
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
    QGuiApplication,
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
user32.SetParent.argtypes = [wt.HWND, wt.HWND]
user32.SetParent.restype = wt.HWND
user32.MoveWindow.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.BOOL]
user32.MoveWindow.restype = wt.BOOL
user32.IsWindow.argtypes = [wt.HWND]
user32.IsWindow.restype = wt.BOOL
user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.ShowWindow.restype = wt.BOOL
user32.RedrawWindow.argtypes = [wt.HWND, wt.LPVOID, wt.HANDLE, wt.UINT]
user32.RedrawWindow.restype = wt.BOOL
GA_ROOT = 2
kernel32 = ctypes.windll.kernel32
GWL_STYLE = -16
GWL_EXSTYLE = -20
WS_CHILD = 0x40000000
WS_POPUP = 0x80000000
WS_VISIBLE = 0x10000000
WS_CLIPCHILDREN = 0x02000000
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
RDW_INVALIDATE = 0x0001
RDW_ERASE = 0x0004
RDW_ALLCHILDREN = 0x0080
RDW_UPDATENOW = 0x0100
RDW_FRAME = 0x0400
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
    s.settimeout(0.6)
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
    """Find the real TightVNC viewer window (TvnWindowClass) belonging to a given PID — never a dialog."""
    found = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def enum_cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        proc_id = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
        if proc_id.value == pid:
            cls_buf = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, cls_buf, 128)
            cls_name = cls_buf.value
            if cls_name != "TvnWindowClass":
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            found.append((hwnd, buf.value))
        return True

    user32.EnumWindows(enum_cb, 0)
    if not found:
        return None
    for hwnd, title in found:
        if "TightVNC" in title or "fakeRemote" in title or "TrollVNC" in title:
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


def _default_capcut_dir() -> str:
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


class SetupDialog(QDialog):
    """Compact popup dialog for Album, FFmpeg, Ports, and iPhone Photos/Files browser."""

    def __init__(self, parent: "FakeRemoteViewer"):
        super().__init__(parent)
        self.viewer = parent
        self.setWindowTitle("Cài đặt fakeRemote & Trình duyệt iPhone")
        self.resize(560, 560)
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
        self.capcut_dir_edit.setPlaceholderText("Chọn thư mục CapCut xuất video (vd: C:\\Users\\...\\Videos)")
        r_cap.addWidget(self.capcut_dir_edit, 1)
        browse_cap_btn = QPushButton("Chọn...")
        browse_cap_btn.clicked.connect(self._browse_capcut_dir)
        r_cap.addWidget(browse_cap_btn)
        cfg.addLayout(r_cap)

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
        self._load_photos()
        self._load_files()

    def _browse_capcut_dir(self):
        start_dir = self.capcut_dir_edit.text().strip() or _default_capcut_dir()
        picked = QFileDialog.getExistingDirectory(self, "Chọn thư mục CapCut xuất video", start_dir)
        if picked:
            self.capcut_dir_edit.setText(picked)

    def _save_settings(self):
        self.viewer.upload_target = self.target_combo.currentData()
        self.viewer.upload_album = self.album_combo.currentText().strip()
        self.viewer.auto_convert_video = self.ffmpeg_chk.isChecked()
        self.viewer.vnc_port = int(self.vnc_port_edit.text().strip() or "5901")
        self.viewer.media_port = int(self.media_port_edit.text().strip() or "5910")
        self.viewer.capcut_watch_dir = self.capcut_dir_edit.text().strip() or _default_capcut_dir()
        self.viewer.capcut_include_subfolders = self.capcut_sub_chk.isChecked()
        self.viewer.capcut_delete_after_send = self.capcut_del_chk.isChecked()
        self.viewer.set_capcut_auto_send(self.capcut_chk.isChecked(), save=False)
        self.viewer._save_config()
        self.viewer.add_log(
            f"[Setup] Đích={self.viewer.upload_target} | Album='{self.viewer.upload_album}' | "
            f"CapCut={'BẬT' if self.viewer.capcut_auto_send else 'TẮT'} ({self.viewer.capcut_watch_dir})"
        )
        self.accept()

    def _load_photos(self):
        try:
            r = requests.get(f"{self.viewer.media_base_url()}/api/photos?limit=50", timeout=5)
            items = r.json().get("photos", [])
            self.photos_tbl.setRowCount(len(items))
            for row, it in enumerate(items):
                cell = QTableWidgetItem(it.get("filename", ""))
                cell.setData(Qt.UserRole, it.get("id", ""))
                self.photos_tbl.setItem(row, 0, cell)
                self.photos_tbl.setItem(row, 1, QTableWidgetItem(it.get("type", "")))
                self.photos_tbl.setItem(row, 2, QTableWidgetItem(f"{it.get('width', 0)}x{it.get('height', 0)}"))
        except Exception:
            pass

    def _load_files(self):
        try:
            r = requests.get(f"{self.viewer.media_base_url()}/api/files", timeout=5)
            items = r.json().get("files", [])
            self.files_tbl.setRowCount(len(items))
            for row, it in enumerate(items):
                self.files_tbl.setItem(row, 0, QTableWidgetItem(it.get("name", "")))
                self.files_tbl.setItem(row, 1, QTableWidgetItem(format_bytes(int(it.get("size", 0)))))
        except Exception:
            pass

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


class FakeRemoteViewer(QMainWindow):
    """Single compact bezel-tight fakeRemote window: TightVNC + Full USB Keyboard + 2-Way Clipboard + Drag-Drop."""

    ios_clip_received = Signal(str)
    capcut_fs_changed = Signal()
    reconnect_ready = Signal(dict)

    def __init__(self):
        super().__init__()
        self.setWindowTitle("fakeRemote")
        ico_path = (Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "fakeremote.ico")
        if not ico_path.is_file():
            ico_path = Path(__file__).resolve().parent / "fakeremote.ico"
        if ico_path.is_file():
            self.setWindowIcon(QIcon(str(ico_path)))
        self.resize(450, 860)
        self.setAcceptDrops(True)

        self.vnc_port = 5901
        self.media_port = 5910
        self.upload_target = "auto"
        self.upload_album = "PC Transfers"
        self.auto_convert_video = find_ffmpeg() is not None
        self.capcut_auto_send = False
        self.capcut_watch_dir = _default_capcut_dir()
        self.capcut_include_subfolders = True
        self.capcut_delete_after_send = False
        self.cached_albums: list[str] = []
        self.logs: list[str] = []

        self.usb_forwarders: dict[str, USBPortForwarder] = {}
        self.active_usb_device_id: int | None = None
        self.vnc_proc: subprocess.Popen | None = None
        self.vnc_container: QWidget | None = None
        self._vnc_hwnd: int | None = None
        self.kbd_client = PersistentRFBKeyboard()
        self.worker = None
        self.scan_worker = None

        self._dragging_from_outside = False
        self._last_pushed_clip = ""
        self._last_ios_clip = ""
        self._suppress_pc_clip_event = False
        self._clip_poll_busy = False
        self._phone_aspect = 1170.0 / 2532.0
        self._top_chrome_h = 60
        self._temp_paste_files: set[str] = set()
        self._upload_queue: list[tuple[list[str], bool, str]] = []
        self._current_upload_delete_paths: list[str] = []
        self._current_upload_tag: str = ""
        self._capcut_watcher = CapCutFolderWatcher()
        self._conn_mode = "usb"  # "usb" or "wifi" — strictly locked, never auto-switches
        self._locked_device: dict | None = None
        self._reconnect_busy = False

        self._load_config()
        self._apply_style()
        self._build_ui()

        # Sync mode_combo with loaded config
        mode_idx = self.mode_combo.findData(self._conn_mode)
        if mode_idx >= 0:
            self.mode_combo.setCurrentIndex(mode_idx)

        # Instant 2-way PC <-> iPhone UTF-8 clipboard sync over USB
        self.ios_clip_received.connect(self._apply_ios_clipboard_to_pc)
        self.reconnect_ready.connect(self._on_reconnect_ready)
        QApplication.clipboard().dataChanged.connect(self._on_pc_clipboard_changed)
        self._clip_pull_timer = QTimer(self)
        self._clip_pull_timer.timeout.connect(self._poll_ios_clipboard)
        self._clip_pull_timer.start(2000)

        # Auto-reconnect ONLY to the exact locked device (never jumps to another iPhone or Wi-Fi)
        self._reconnect_timer = QTimer(self)
        self._reconnect_timer.timeout.connect(self._check_auto_reconnect)
        self._reconnect_timer.start(2500)

        # Monitor external file drags over the embedded TightVNC viewport
        self._drag_timer = QTimer(self)
        self._drag_timer.timeout.connect(self._poll_external_drag)
        self._drag_timer.start(40)

        # Event-driven CapCut watcher (0% CPU when idle; 1s timer runs ONLY while a video is actively rendering)
        self.capcut_fs_changed.connect(self._on_capcut_fs_changed)
        self._capcut_timer = QTimer(self)
        self._capcut_timer.timeout.connect(self._poll_capcut_folder)
        if self.capcut_auto_send:
            self.set_capcut_auto_send(True, save=False)
        else:
            self._update_capcut_btn()

        self._force_reconnect_on_scan = False
        self.scan_devices()

    def _load_config(self):
        cfg_file = _config_path()
        if not cfg_file.is_file():
            return
        try:
            data = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.upload_target = data.get("upload_target", self.upload_target)
            self.upload_album = data.get("upload_album", self.upload_album)
            self.auto_convert_video = bool(data.get("auto_convert_video", self.auto_convert_video))
            self.vnc_port = int(data.get("vnc_port", self.vnc_port))
            self.media_port = int(data.get("media_port", self.media_port))
            self.capcut_auto_send = bool(data.get("capcut_auto_send", False))
            watch_dir = data.get("capcut_watch_dir", "")
            if watch_dir and os.path.isdir(watch_dir):
                self.capcut_watch_dir = watch_dir
            self.capcut_include_subfolders = bool(data.get("capcut_include_subfolders", True))
            self.capcut_delete_after_send = bool(data.get("capcut_delete_after_send", False))
            cm = data.get("conn_mode", "usb")
            if cm in ("usb", "wifi"):
                self._conn_mode = cm
        except Exception:
            pass

    def _save_config(self):
        data = {
            "upload_target": self.upload_target,
            "upload_album": self.upload_album,
            "auto_convert_video": self.auto_convert_video,
            "vnc_port": self.vnc_port,
            "media_port": self.media_port,
            "capcut_auto_send": self.capcut_auto_send,
            "capcut_watch_dir": self.capcut_watch_dir,
            "capcut_include_subfolders": self.capcut_include_subfolders,
            "capcut_delete_after_send": self.capcut_delete_after_send,
            "conn_mode": self._conn_mode,
        }
        try:
            _config_path().write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _apply_style(self):
        self.setStyleSheet("""
            QMainWindow, QDialog, QWidget {
                background-color: #0b0f19;
                color: #f1f5f9;
                font-family: "Segoe UI", sans-serif;
                font-size: 12px;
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
                width: 22px;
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

        # --- Slim Compact Toolbar (38px) ---
        self.tb_widget = QWidget()
        self.tb_widget.setFixedHeight(38)
        self.tb_widget.setStyleSheet("background-color: #111827; border-bottom: 1px solid #1f2937;")
        tb = QHBoxLayout(self.tb_widget)
        tb.setContentsMargins(8, 4, 8, 4)
        tb.setSpacing(6)

        self.mode_combo = QComboBox()
        self.mode_combo.setFocusPolicy(Qt.NoFocus)
        self.mode_combo.setFixedWidth(64)
        self.mode_combo.addItem("USB", "usb")
        self.mode_combo.addItem("Wi-Fi", "wifi")
        self.mode_combo.setToolTip("Chọn chế độ kết nối cố định (USB hoặc Wi-Fi — không bao giờ tự nhảy chế độ)")
        self.mode_combo.activated.connect(self._on_mode_changed)
        tb.addWidget(self.mode_combo)

        self.dev_combo = QComboBox()
        self.dev_combo.setEditable(False)
        self.dev_combo.setFocusPolicy(Qt.NoFocus)
        self.dev_combo.setMinimumWidth(80)
        self.dev_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.dev_combo.setMinimumContentsLength(10)
        self.dev_combo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.dev_combo.activated.connect(self._on_device_chosen)
        tb.addWidget(self.dev_combo, 1)

        self.scan_btn = QToolButton()
        self.scan_btn.setText("↻")
        self.scan_btn.setFocusPolicy(Qt.NoFocus)
        self.scan_btn.setToolTip("Kết nối lại / Quét lại thiết bị")
        self.scan_btn.clicked.connect(self.reload_connection)
        tb.addWidget(self.scan_btn)

        self.send_btn = QToolButton()
        self.send_btn.setText("📤")
        self.send_btn.setFocusPolicy(Qt.NoFocus)
        self.send_btn.setToolTip("Chọn Ảnh / Video / File gửi lên iPhone")
        self.send_btn.clicked.connect(self.pick_and_upload)
        tb.addWidget(self.send_btn)

        self.qr_btn = QToolButton()
        self.qr_btn.setIcon(_make_qr_icon())
        self.qr_btn.setIconSize(QSize(16, 16))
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
            self.capcut_btn.setText("🎬")
        self.capcut_btn.setCheckable(True)
        self.capcut_btn.setFocusPolicy(Qt.NoFocus)
        self.capcut_btn.clicked.connect(self.toggle_capcut_auto_send)
        tb.addWidget(self.capcut_btn)

        self.setup_btn = QToolButton()
        self.setup_btn.setText("⚙")
        self.setup_btn.setFocusPolicy(Qt.NoFocus)
        self.setup_btn.setToolTip("Cài đặt Album, CapCut Auto-Send, FFmpeg & Duyệt ảnh iPhone")
        self.setup_btn.clicked.connect(self.open_setup)
        tb.addWidget(self.setup_btn)

        root.addWidget(self.tb_widget)

        # --- Slim Status + Progress Strip (22px) ---
        self.st_widget = QWidget()
        self.st_widget.setFixedHeight(22)
        self.st_widget.setStyleSheet("background-color: #0b0f19; border-bottom: 1px solid #1e293b;")
        st = QHBoxLayout(self.st_widget)
        st.setContentsMargins(8, 2, 8, 2)
        st.setSpacing(6)
        self.status_lbl = QLabel("Đang tìm iPhone (USB / Wi-Fi)...")
        self.status_lbl.setStyleSheet("color: #8b949e; font-size: 11px;")
        self.status_lbl.setMinimumWidth(0)
        self.status_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        st.addWidget(self.status_lbl, 1)

        self.progress = QProgressBar()
        self.progress.setFixedSize(72, 14)
        self.progress.setValue(0)
        sp_prog = QSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        sp_prog.setRetainSizeWhenHidden(True)
        self.progress.setSizePolicy(sp_prog)
        self.progress.hide()
        st.addWidget(self.progress)
        root.addWidget(self.st_widget)

        # --- TightVNC Viewport Container (native Win32 child HWND so SetParent never corrupts Qt toolbar) ---
        self.viewport = QWidget()
        self.viewport.setAttribute(Qt.WA_NativeWindow, True)
        self.viewport.setStyleSheet("background-color: #000000;")
        self.viewport_layout = QVBoxLayout(self.viewport)
        self.viewport_layout.setContentsMargins(0, 0, 0, 0)
        self.placeholder_lbl = QLabel("Đang kết nối fakeRemote...\n\nGõ full bàn phím & kéo thả Ảnh / Video thẳng vào đây!")
        self.placeholder_lbl.setAlignment(Qt.AlignCenter)
        self.placeholder_lbl.setStyleSheet("color: #8b949e; font-size: 13px;")
        self.viewport_layout.addWidget(self.placeholder_lbl)
        root.addWidget(self.viewport, 1)

        # Top-level translucent Drop Overlay
        self.overlay = DropOverlay(self)
        self.overlay.files_dropped.connect(self.start_upload)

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

    def _snap_window_to_aspect(self, target_viewport_h: int | None = None):
        if self.isMaximized() or self.isFullScreen():
            return
        chrome_h = self._top_chrome_height()
        vp_h = target_viewport_h if target_viewport_h else max(self.viewport.height(), 500)
        vp_w = max(int(round(vp_h * self._phone_aspect)), 220)
        vp_h = max(int(round(vp_w / self._phone_aspect)), 300)
        self.resize(vp_w, vp_h + chrome_h)

    def nativeEvent(self, eventType, message):
        if eventType in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            msg = wt.MSG.from_address(int(message))
            if msg.message == WM_SIZING and self._phone_aspect > 0:
                rect = wt.RECT.from_address(msg.lParam)
                edge = msg.wParam
                dpr = self.devicePixelRatioF() or 1.0
                extra_w, extra_h = self._frame_extra_size_phys()
                aspect = self._phone_aspect
                min_w = int(round(200 * dpr))
                min_h = int(round(300 * dpr))

                cur_vp_w = max((rect.right - rect.left) - extra_w, min_w)
                cur_vp_h = max((rect.bottom - rect.top) - extra_h, min_h)

                if edge in (WMSZ_LEFT, WMSZ_RIGHT):
                    new_vp_h = max(int(round(cur_vp_w / aspect)), min_h)
                    rect.bottom = rect.top + new_vp_h + extra_h
                elif edge in (WMSZ_TOP, WMSZ_BOTTOM):
                    new_vp_w = max(int(round(cur_vp_h * aspect)), min_w)
                    rect.right = rect.left + new_vp_w + extra_w
                else:
                    new_vp_w = max(int(round(cur_vp_h * aspect)), min_w)
                    if edge in (WMSZ_TOPLEFT, WMSZ_BOTTOMLEFT):
                        rect.left = rect.right - (new_vp_w + extra_w)
                    else:
                        rect.right = rect.left + new_vp_w + extra_w
                return True, 1
            elif msg.message == WM_EXITSIZEMOVE and self._phone_aspect > 0:
                if not self.isMaximized() and not self.isFullScreen():
                    vp_w = self.viewport.width()
                    vp_h = self.viewport.height()
                    if vp_w > 0 and vp_h > 0:
                        ideal_h = int(round(vp_w / self._phone_aspect))
                        if abs(vp_h - ideal_h) > 1:
                            QTimer.singleShot(0, lambda h=ideal_h: self._snap_window_to_aspect(h))
        return super().nativeEvent(eventType, message)

    def _sync_vnc_hwnd_geometry(self):
        """Keep the Win32 SetParent-embedded TightVNC viewport strictly matched to self.viewport."""
        hwnd = self._vnc_hwnd
        if not hwnd or not user32.IsWindow(hwnd) or self.isMinimized() or not self.isVisible():
            return
        vp_hwnd = int(self.viewport.winId())
        cr = wt.RECT()
        if vp_hwnd and user32.GetClientRect(vp_hwnd, ctypes.byref(cr)):
            w = cr.right - cr.left
            h = cr.bottom - cr.top
            if w > 0 and h > 0:
                user32.MoveWindow(hwnd, 0, 0, w, h, True)
                user32.RedrawWindow(hwnd, None, None, RDW_INVALIDATE | RDW_UPDATENOW | RDW_ALLCHILDREN)

    def _restore_after_minimize(self):
        if self.isMinimized() or not self.isVisible():
            return
        self._sync_vnc_hwnd_geometry()
        if hasattr(self, "tb_widget"):
            self.tb_widget.update()
        if hasattr(self, "st_widget"):
            self.st_widget.update()
        self.update()
        main_hwnd = int(self.winId())
        if main_hwnd:
            user32.RedrawWindow(main_hwnd, None, None, RDW_INVALIDATE | RDW_ERASE | RDW_ALLCHILDREN | RDW_UPDATENOW)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_vnc_hwnd_geometry()
        if hasattr(self, "overlay") and self.overlay.isVisible():
            self.overlay.setGeometry(self._viewport_global_rect())

    def _on_pc_clipboard_changed(self):
        if self._suppress_pc_clip_event:
            return
        text = QApplication.clipboard().text()
        if not text or text == self._last_pushed_clip:
            return
        self._last_pushed_clip = text
        self._last_ios_clip = text
        self._push_clipboard_async(text)

    def _push_clipboard_async(self, text: str):
        host, port, _ = self.resolve_endpoint("media")
        if not host:
            return
        url = f"http://{host}:{port}/api/clipboard"
        payload = text.encode("utf-8")

        def _send():
            try:
                requests.post(
                    url,
                    data=payload,
                    headers={"Content-Type": "text/plain; charset=utf-8"},
                    timeout=2,
                )
            except Exception:
                pass

        threading.Thread(target=_send, daemon=True).start()

    def _poll_ios_clipboard(self):
        if self._clip_poll_busy or self._reconnect_busy:
            return
        if not self.isVisible() or self.isMinimized():
            return
        if self.scan_worker and self.scan_worker.isRunning():
            return
        if not self.vnc_proc or self.vnc_proc.poll() is not None:
            return
        host, port, _ = self.resolve_endpoint("media")
        if not host:
            return
        self._clip_poll_busy = True
        url = f"http://{host}:{port}/api/clipboard"

        def _fetch():
            try:
                r = requests.get(url, timeout=1.5)
                if r.status_code == 200:
                    data = r.json()
                    if data.get("ok"):
                        ios_text = data.get("text", "")
                        if ios_text and ios_text != self._last_ios_clip and ios_text != self._last_pushed_clip:
                            self._last_ios_clip = ios_text
                            self._last_pushed_clip = ios_text
                            self.ios_clip_received.emit(ios_text)
            except Exception:
                pass
            finally:
                self._clip_poll_busy = False

        threading.Thread(target=_fetch, daemon=True).start()

    def _apply_ios_clipboard_to_pc(self, text: str):
        self._suppress_pc_clip_event = True
        try:
            QApplication.clipboard().setText(text)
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
            self.overlay.show_over(self._viewport_global_rect())

    def dropEvent(self, event: QDropEvent):
        self.overlay.hide()
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            self.start_upload(paths)

    def _try_paste_clipboard_media(self) -> bool:
        """If Windows clipboard holds a screenshot/image or copied files, upload them straight to iPhone."""
        clip = QApplication.clipboard()
        mime = clip.mimeData()
        if not mime:
            return False

        # 1. Copied files/videos/photos from Windows Explorer (Ctrl+C -> Ctrl+V)
        if mime.hasUrls():
            paths = [u.toLocalFile() for u in mime.urls() if u.isLocalFile() and os.path.isfile(u.toLocalFile())]
            if paths:
                self.start_upload(paths)
                return True

        # 2. Screenshot (Win+Shift+S) or copied image -> save temp PNG & push straight to iPhone Photos
        if mime.hasImage():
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
        if (event.modifiers() & Qt.ControlModifier) and event.key() == Qt.Key_V:
            if self._try_paste_clipboard_media():
                event.accept()
                return
        ks = qt_event_to_keysym(event)
        if ks is not None:
            self.kbd_client.send_key(ks, True)
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event):
        ks = qt_event_to_keysym(event)
        if ks is not None:
            self.kbd_client.send_key(ks, False)
            event.accept()
            return
        super().keyReleaseEvent(event)

    def _release_ios_modifiers_if_left(self):
        fg = user32.GetForegroundWindow()
        my_hwnd = int(self.winId())
        root_fg = user32.GetAncestor(fg, GA_ROOT) if fg else 0
        if root_fg != my_hwnd:
            self.kbd_client.release_modifiers()

    def changeEvent(self, event):
        if event.type() == QEvent.WindowStateChange:
            if not self.isMinimized():
                QTimer.singleShot(50, self._restore_after_minimize)
                QTimer.singleShot(200, self._restore_after_minimize)
        elif event.type() == QEvent.ActivationChange and not self.isActiveWindow():
            QTimer.singleShot(30, self._release_ios_modifiers_if_left)
        super().changeEvent(event)

    def focusOutEvent(self, event):
        self.kbd_client.release_all()
        QTimer.singleShot(30, self._release_ios_modifiers_if_left)
        super().focusOutEvent(event)

    def add_log(self, msg: str):
        self.logs.append(msg)
        self.status_lbl.setText(msg[:90])

    def _clear_usb_forwarders(self):
        for fw in self.usb_forwarders.values():
            fw.close()
        self.usb_forwarders.clear()
        self.active_usb_device_id = None

    def _ensure_usb_forwarders(self, device_id: int, udid: str | None = None):
        if self.active_usb_device_id == device_id and "media" in self.usb_forwarders:
            return
        self._clear_usb_forwarders()
        # Raw zero-overhead 256KB pipe for silky-smooth swiping (keyboard goes via PersistentRFBKeyboard)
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
        if new_mode == self._conn_mode:
            return
        self._conn_mode = new_mode
        self._save_config()
        self._locked_device = None
        self._kill_vnc_proc()
        self._clear_usb_forwarders()
        self.scan_devices()

    def reload_connection(self):
        """Hard-reset VNC viewer & USB tunnels (same as restarting the app) so Reload never leaves a black screen."""
        self._kill_vnc_proc()
        self._clear_usb_forwarders()
        self._force_reconnect_on_scan = True
        self.scan_devices()

    def scan_devices(self):
        if self.scan_worker and self.scan_worker.isRunning():
            return
        self.scan_btn.setEnabled(False)
        mode_lbl = "USB" if self._conn_mode == "usb" else "Wi-Fi"
        self.status_lbl.setText(f"Đang quét {mode_lbl}...")
        self.scan_worker = ScanDevicesWorker(self.vnc_port, self.media_port, mode=self._conn_mode)
        self.scan_worker.found_signal.connect(self._on_scan_done)
        self.scan_worker.start()

    def _on_scan_done(self, devices: list):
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
                self._locked_device = devices[matched_idx]
                if force_reconn or not self.vnc_proc or self.vnc_proc.poll() is not None:
                    self._connect_selected_device()
            else:
                # Keep locked device waiting rather than switching to a different iPhone!
                self.status_lbl.setText(f"Đang chờ đúng máy cũ kết nối lại ({prev_key})...")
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
        dev = self.current_device()
        if dev:
            self._locked_device = dev
            self._kill_vnc_proc()
            self._clear_usb_forwarders()
            self._connect_selected_device()

    def _check_auto_reconnect(self):
        """If the locked device dropped or its USB device_id changed, probe ONLY that exact device and reconnect."""
        if not self._locked_device or self._reconnect_busy or self._force_reconnect_on_scan:
            return
        if self.scan_worker and self.scan_worker.isRunning():
            return
        locked = dict(self._locked_device)
        if locked.get("mode") != self._conn_mode:
            return

        vnc_dead = (self.vnc_proc is None or self.vnc_proc.poll() is not None)
        id_changed = False
        if locked["mode"] == "usb":
            target_udid = locked.get("udid")
            for u in usbmux_list_usb_devices():
                if u.get("udid") == target_udid:
                    if u.get("device_id") != locked.get("device_id"):
                        id_changed = True
                    break

        if not vnc_dead and not id_changed:
            return

        self._reconnect_busy = True
        self.status_lbl.setText(f"Mất kết nối ({locked.get('label', '')[:28]}) — đang tự nối lại...")
        self.status_lbl.setStyleSheet("color: #f59e0b; font-size: 11px; font-weight: 600;")

        def _probe():
            try:
                if locked["mode"] == "usb":
                    target_udid = locked.get("udid")
                    for u in usbmux_list_usb_devices():
                        if u.get("udid") == target_udid:
                            s = usbmux_connect_device(u["device_id"], self.vnc_port, timeout=1.2)
                            s.close()
                            updated = dict(locked)
                            updated["device_id"] = u["device_id"]
                            self.reconnect_ready.emit(updated)
                            return
                else:
                    ip = locked.get("ip")
                    if ip:
                        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                        s.settimeout(1.0)
                        try:
                            if s.connect_ex((ip, self.vnc_port)) == 0:
                                self.reconnect_ready.emit(locked)
                        finally:
                            s.close()
            except Exception:
                pass
            finally:
                self._reconnect_busy = False

        threading.Thread(target=_probe, daemon=True).start()

    def _on_reconnect_ready(self, dev: dict):
        if not self._locked_device or self._locked_device.get("key") != dev.get("key"):
            return
        self._locked_device = dev
        # Update matching combo item data with refreshed USB device_id
        for i in range(self.dev_combo.count()):
            item_dev = self.dev_combo.itemData(i)
            if isinstance(item_dev, dict) and item_dev.get("key") == dev.get("key"):
                self.dev_combo.setItemData(i, dev)
                self.dev_combo.setCurrentIndex(i)
                break
        self._kill_vnc_proc()
        self._clear_usb_forwarders()
        self._connect_selected_device()

    def _kill_vnc_proc(self):
        if self._vnc_hwnd is not None:
            hwnd = self._vnc_hwnd
            self._vnc_hwnd = None
            try:
                if user32.IsWindow(hwnd):
                    user32.ShowWindow(hwnd, 0)
                    user32.SetParent(hwnd, 0)
            except Exception:
                pass
        if self.vnc_container is not None:
            self.vnc_container.hide()
            self.viewport_layout.removeWidget(self.vnc_container)
            self.vnc_container.setParent(None)
            self.vnc_container.deleteLater()
            self.vnc_container = None
        if self.vnc_proc is not None:
            proc = self.vnc_proc
            self.vnc_proc = None
            try:
                proc.terminate()
                proc.wait(timeout=0.8)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=0.8)
                except Exception:
                    pass

    def _connect_selected_device(self):
        host, vnc_p, is_usb = self.resolve_endpoint("vnc")
        if not host:
            return
        media_url = f"{self.media_base_url()}/api/albums"

        def _fetch_albums():
            try:
                r = requests.get(media_url, timeout=2)
                self.cached_albums = r.json().get("albums", [])
            except Exception:
                pass

        threading.Thread(target=_fetch_albums, daemon=True).start()

        detected = probe_rfb_aspect(host, vnc_p)
        if detected and 0.3 < detected < 3.0:
            self._phone_aspect = detected
        self._snap_window_to_aspect(min(max(self.viewport.height(), 680), 840))

        tag = "USB siêu tốc" if is_usb else host
        self.setWindowTitle(f"fakeRemote ({tag})")
        self.status_lbl.setText(f"Đã kết nối ({tag}) — Full bàn phím & kéo thả ảnh/video")
        self.status_lbl.setStyleSheet("color: #3fb950; font-size: 11px; font-weight: 600;")
        self.kbd_client.set_target(host, vnc_p)
        self._embed_tightvnc(host, vnc_p, is_usb)
        if self._upload_queue and not (self.worker and self.worker.isRunning()):
            QTimer.singleShot(300, self._drain_upload_queue)

    def _embed_tightvnc(self, host: str, port: int, is_usb: bool = True):
        exe = find_tightvnc()
        if not exe:
            QMessageBox.warning(self, "Thiếu TightVNC", "Không tìm thấy tvnviewer.exe trên máy.")
            return
        self._kill_vnc_proc()
        self.placeholder_lbl.show()
        # Over USB: lowest zlib compression (1) cuts iPhone CPU encode latency 3-5x while keeping sharp JPEG quality (8)
        comp = "1" if is_usb else "4"
        jpgq = "8" if is_usb else "6"
        self.vnc_proc = subprocess.Popen(
            [
                exe,
                f"-host={host}",
                f"-port={port}",
                "-scale=auto",
                "-showcontrols=no",
                "-encoding=tight",
                f"-compressionlevel={comp}",
                f"-jpegimagequality={jpgq}",
                "-copyrect=yes",
            ]
        )
        self._embed_attempts = 0
        QTimer.singleShot(250, self._try_attach_vnc_hwnd)

    def _try_attach_vnc_hwnd(self):
        if not self.vnc_proc or self.vnc_proc.poll() is not None:
            return
        hwnd = find_hwnd_for_pid(self.vnc_proc.pid)
        if not hwnd:
            self._embed_attempts += 1
            if self._embed_attempts < 30:
                QTimer.singleShot(200, self._try_attach_vnc_hwnd)
            return

        # Embed TvnWindowClass via pure Win32 SetParent into self.viewport (immune to Qt6 QWindowContainer minimize black-screen bug)
        vp_hwnd = int(self.viewport.winId())
        vp_style = user32.GetWindowLongW(vp_hwnd, GWL_STYLE)
        user32.SetWindowLongW(vp_hwnd, GWL_STYLE, vp_style | WS_CLIPCHILDREN)

        style = user32.GetWindowLongW(hwnd, GWL_STYLE)
        style &= ~(WS_POPUP | WS_CAPTION | WS_BORDER | WS_DLGFRAME | WS_THICKFRAME | WS_MINIMIZEBOX | WS_MAXIMIZEBOX | WS_SYSMENU)
        style |= (WS_CHILD | WS_VISIBLE)
        user32.SetWindowLongW(hwnd, GWL_STYLE, style)
        exstyle = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        exstyle &= ~(WS_EX_CLIENTEDGE | WS_EX_WINDOWEDGE | WS_EX_DLGMODALFRAME | WS_EX_STATICEDGE)
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, exstyle)
        user32.SetParent(hwnd, vp_hwnd)
        user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED)

        self._vnc_hwnd = hwnd
        self.placeholder_lbl.hide()
        self._sync_vnc_hwnd_geometry()
        self.overlay.raise_()
        QTimer.singleShot(50, self._snap_window_to_aspect)
        QTimer.singleShot(120, self._sync_vnc_hwnd_geometry)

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
        self.kbd_client.release_modifiers()
        self.snip_overlay.start_snip()

    def _on_qr_snipped(self, tmp_path: str):
        self._temp_paste_files.add(tmp_path)
        self.add_log("[QR] Đã chụp vùng QR/Ảnh -> Đang bắn thẳng vào Album Ảnh iPhone...")
        self.start_upload([tmp_path], source_tag="QR")

    def capture_iphone_screen_to_clipboard(self, _pos=None):
        screen = QGuiApplication.primaryScreen()
        if not screen:
            return
        vp_rect = self._viewport_global_rect()
        pm = screen.grabWindow(0, vp_rect.x(), vp_rect.y(), vp_rect.width(), vp_rect.height())
        if not pm.isNull():
            QApplication.clipboard().setPixmap(pm)
            self.add_log("[QR] Đã chụp màn hình iPhone -> Copy vào Clipboard PC!")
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
        if not valid:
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
        self.progress.setValue(0)
        self.progress.show()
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

    def _on_upload_done(self, ok: int, fail: int):
        self.progress.hide()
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
            self.status_lbl.setText(f"{prefix}Đã gửi xong {ok} mục vào iPhone (Album: {self.upload_album or 'Gần đây'})")
            self.status_lbl.setStyleSheet("color: #3fb950; font-size: 11px; font-weight: 600;")
        else:
            self.status_lbl.setText(f"{prefix}Hoàn tất: {ok} thành công, {fail} lỗi (xem ⚙ -> Nhật ký)")
            self.status_lbl.setStyleSheet("color: #f85149; font-size: 11px; font-weight: 600;")
        if self._upload_queue:
            QTimer.singleShot(150, self._drain_upload_queue)

    def start_download(self, url: str, dest: str):
        if self.worker and self.worker.isRunning():
            return
        self.progress.setValue(0)
        self.progress.show()
        self.worker = DownloadWorker(url, dest)
        self.worker.log_signal.connect(self.add_log)
        self.worker.progress_signal.connect(self.progress.setValue)
        self.worker.done_signal.connect(lambda ok, info: (self.progress.hide(), self.add_log(info)))
        self.worker.start()

    def open_setup(self):
        self.kbd_client.release_modifiers()
        dlg = SetupDialog(self)
        dlg.exec()

    def closeEvent(self, event):
        self._drag_timer.stop()
        self._clip_pull_timer.stop()
        self._reconnect_timer.stop()
        self._capcut_timer.stop()
        self._capcut_watcher.stop_listening()
        self.kbd_client.release_all()
        self.kbd_client.close()
        if hasattr(self, "overlay"):
            self.overlay.close()
        if hasattr(self, "snip_overlay"):
            self.snip_overlay.close()
        self._kill_vnc_proc()
        self._clear_usb_forwarders()
        super().closeEvent(event)


def main():
    app = QApplication(sys.argv)
    win = FakeRemoteViewer()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
