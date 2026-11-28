import os
import sys
import time
import queue
import struct
import socket
import ctypes
import threading
import ctypes.wintypes as wt
import subprocess
import urllib.parse
from pathlib import Path

import requests
from PySide6.QtCore import Qt, QTimer, QPoint, QRect, Signal
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QWindow, QCursor, QIcon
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
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from trollvnc_plus import (
    USBPortForwarder,
    ScanDevicesWorker,
    UploadWorker,
    DownloadWorker,
    find_ffmpeg,
    find_tightvnc,
    format_bytes,
)

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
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
        self.resize(560, 480)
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

    def _save_settings(self):
        self.viewer.upload_target = self.target_combo.currentData()
        self.viewer.upload_album = self.album_combo.currentText().strip()
        self.viewer.auto_convert_video = self.ffmpeg_chk.isChecked()
        self.viewer.vnc_port = int(self.vnc_port_edit.text().strip() or "5901")
        self.viewer.media_port = int(self.media_port_edit.text().strip() or "5910")
        self.viewer.add_log(
            f"[Setup] Đích={self.viewer.upload_target} | Album='{self.viewer.upload_album}' | FFmpeg={self.viewer.auto_convert_video}"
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
        self.cached_albums: list[str] = []
        self.logs: list[str] = []

        self.usb_forwarders: dict[str, USBPortForwarder] = {}
        self.active_usb_device_id: int | None = None
        self.vnc_proc: subprocess.Popen | None = None
        self.vnc_container: QWidget | None = None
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

        self._apply_style()
        self._build_ui()

        # Instant 2-way PC <-> iPhone UTF-8 clipboard sync over USB
        self.ios_clip_received.connect(self._apply_ios_clipboard_to_pc)
        QApplication.clipboard().dataChanged.connect(self._on_pc_clipboard_changed)
        self._clip_pull_timer = QTimer(self)
        self._clip_pull_timer.timeout.connect(self._poll_ios_clipboard)
        self._clip_pull_timer.start(600)

        # Monitor external file drags over the embedded TightVNC viewport
        self._drag_timer = QTimer(self)
        self._drag_timer.timeout.connect(self._poll_external_drag)
        self._drag_timer.start(40)

        self.scan_devices()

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
        tb_widget = QWidget()
        tb_widget.setFixedHeight(38)
        tb_widget.setStyleSheet("background-color: #111827; border-bottom: 1px solid #1f2937;")
        tb = QHBoxLayout(tb_widget)
        tb.setContentsMargins(8, 4, 8, 4)
        tb.setSpacing(6)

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
        self.scan_btn.setToolTip("Quét lại USB & Wi-Fi")
        self.scan_btn.clicked.connect(self.scan_devices)
        tb.addWidget(self.scan_btn)

        self.send_btn = QToolButton()
        self.send_btn.setText("📤")
        self.send_btn.setFocusPolicy(Qt.NoFocus)
        self.send_btn.setToolTip("Chọn Ảnh / Video / File gửi lên iPhone")
        self.send_btn.clicked.connect(self.pick_and_upload)
        tb.addWidget(self.send_btn)

        self.setup_btn = QToolButton()
        self.setup_btn.setText("⚙")
        self.setup_btn.setFocusPolicy(Qt.NoFocus)
        self.setup_btn.setToolTip("Cài đặt Album, FFmpeg & Duyệt ảnh iPhone")
        self.setup_btn.clicked.connect(self.open_setup)
        tb.addWidget(self.setup_btn)

        root.addWidget(tb_widget)

        # --- Slim Status + Progress Strip (22px) ---
        st_widget = QWidget()
        st_widget.setFixedHeight(22)
        st_widget.setStyleSheet("background-color: #0b0f19; border-bottom: 1px solid #1e293b;")
        st = QHBoxLayout(st_widget)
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
        root.addWidget(st_widget)

        # --- TightVNC Viewport Container ---
        self.viewport = QWidget()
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

    def _viewport_global_rect(self) -> QRect:
        return QRect(self.viewport.mapToGlobal(QPoint(0, 0)), self.viewport.size())

    def _frame_extra_size(self) -> tuple[int, int]:
        fg = self.frameGeometry()
        g = self.geometry()
        extra_w = max(fg.width() - g.width(), 0)
        extra_h = max(fg.height() - g.height(), 0) + self._top_chrome_h
        return extra_w, extra_h

    def _snap_window_to_aspect(self, target_viewport_h: int | None = None):
        vp_h = target_viewport_h if target_viewport_h else max(self.viewport.height(), 500)
        vp_w = max(int(round(vp_h * self._phone_aspect)), 220)
        self.resize(vp_w, vp_h + self._top_chrome_h)

    def nativeEvent(self, eventType, message):
        if eventType in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            msg = wt.MSG.from_address(int(message))
            if msg.message == WM_SIZING and self._phone_aspect > 0:
                rect = wt.RECT.from_address(msg.lParam)
                edge = msg.wParam
                extra_w, extra_h = self._frame_extra_size()
                aspect = self._phone_aspect

                cur_vp_w = max((rect.right - rect.left) - extra_w, 200)
                cur_vp_h = max((rect.bottom - rect.top) - extra_h, 300)

                if edge in (WMSZ_LEFT, WMSZ_RIGHT):
                    new_vp_h = max(int(round(cur_vp_w / aspect)), 300)
                    rect.bottom = rect.top + new_vp_h + extra_h
                elif edge in (WMSZ_TOP, WMSZ_BOTTOM):
                    new_vp_w = max(int(round(cur_vp_h * aspect)), 200)
                    rect.right = rect.left + new_vp_w + extra_w
                else:
                    new_vp_w = max(int(round(cur_vp_h * aspect)), 200)
                    if edge in (WMSZ_TOPLEFT, WMSZ_BOTTOMLEFT):
                        rect.left = rect.right - (new_vp_w + extra_w)
                    else:
                        rect.right = rect.left + new_vp_w + extra_w
                return True, 1
        return super().nativeEvent(eventType, message)

    def resizeEvent(self, event):
        super().resizeEvent(event)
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
        if self._clip_poll_busy:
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
        lbtn_down = bool(user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000)
        global_pos = QCursor.pos()
        vp_rect = self._viewport_global_rect()
        inside = vp_rect.contains(global_pos)

        if not lbtn_down:
            self._dragging_from_outside = False
            if self.overlay.isVisible():
                self.overlay.hide()
            return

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

    def keyPressEvent(self, event):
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

    def focusOutEvent(self, event):
        self.kbd_client.release_all()
        super().focusOutEvent(event)

    def add_log(self, msg: str):
        self.logs.append(msg)
        self.status_lbl.setText(msg[:90])

    def _clear_usb_forwarders(self):
        for fw in self.usb_forwarders.values():
            fw.close()
        self.usb_forwarders.clear()
        self.active_usb_device_id = None

    def _ensure_usb_forwarders(self, device_id: int):
        if self.active_usb_device_id == device_id and "media" in self.usb_forwarders:
            return
        self._clear_usb_forwarders()
        self.usb_forwarders["vnc"] = USBPortForwarder(device_id, self.vnc_port, rfb_fix_ctrl=True)
        self.usb_forwarders["media"] = USBPortForwarder(device_id, self.media_port)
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
            self._ensure_usb_forwarders(dev["device_id"])
            return ("127.0.0.1", self.usb_forwarders[kind].local_port, True)
        port = self.vnc_port if kind == "vnc" else self.media_port
        return (dev["ip"], port, False)

    def media_base_url(self) -> str:
        h, p, _ = self.resolve_endpoint("media")
        return f"http://{h}:{p}"

    def scan_devices(self):
        if self.scan_worker and self.scan_worker.isRunning():
            return
        self.scan_btn.setEnabled(False)
        self.status_lbl.setText("Đang quét USB & Wi-Fi...")
        self.scan_worker = ScanDevicesWorker(self.vnc_port, self.media_port)
        self.scan_worker.found_signal.connect(self._on_scan_done)
        self.scan_worker.start()

    def _on_scan_done(self, devices: list):
        self.scan_btn.setEnabled(True)
        self.dev_combo.clear()
        if not devices:
            self.status_lbl.setText("Không tìm thấy iPhone — kiểm tra cáp USB / Wi-Fi")
            return
        best_idx = 0
        for i, d in enumerate(devices):
            self.dev_combo.addItem(d["label"], d)
            if d["mode"] == "usb" and d["media"]:
                best_idx = i
        self.dev_combo.setCurrentIndex(best_idx)
        self._connect_selected_device()

    def _on_device_chosen(self, _idx: int):
        self._connect_selected_device()

    def _kill_vnc_proc(self):
        if self.vnc_container is not None:
            self.viewport_layout.removeWidget(self.vnc_container)
            self.vnc_container.deleteLater()
            self.vnc_container = None
        if self.vnc_proc is not None:
            try:
                self.vnc_proc.terminate()
            except Exception:
                pass
            self.vnc_proc = None

    def _connect_selected_device(self):
        host, vnc_p, is_usb = self.resolve_endpoint("vnc")
        if not host:
            return
        try:
            r = requests.get(f"{self.media_base_url()}/api/albums", timeout=2)
            self.cached_albums = r.json().get("albums", [])
        except Exception:
            pass

        detected = probe_rfb_aspect(host, vnc_p)
        if detected and 0.3 < detected < 3.0:
            self._phone_aspect = detected
        self._snap_window_to_aspect(min(max(self.viewport.height(), 680), 840))

        tag = "USB siêu tốc" if is_usb else host
        self.setWindowTitle(f"fakeRemote ({tag})")
        self.status_lbl.setText(f"Đã kết nối ({tag}) — Full bàn phím & kéo thả ảnh/video")
        self.status_lbl.setStyleSheet("color: #3fb950; font-size: 11px; font-weight: 600;")
        self.kbd_client.set_target(host, vnc_p)
        self._embed_tightvnc(host, vnc_p)

    def _embed_tightvnc(self, host: str, port: int):
        exe = find_tightvnc()
        if not exe:
            QMessageBox.warning(self, "Thiếu TightVNC", "Không tìm thấy tvnviewer.exe trên máy.")
            return
        self._kill_vnc_proc()
        self.placeholder_lbl.show()
        self.vnc_proc = subprocess.Popen(
            [exe, f"-host={host}", f"-port={port}", "-scale=auto", "-showcontrols=no"]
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

        style = user32.GetWindowLongW(hwnd, GWL_STYLE)
        style &= ~(WS_CAPTION | WS_BORDER | WS_DLGFRAME | WS_THICKFRAME | WS_MINIMIZEBOX | WS_MAXIMIZEBOX | WS_SYSMENU)
        user32.SetWindowLongW(hwnd, GWL_STYLE, style)
        exstyle = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        exstyle &= ~(WS_EX_CLIENTEDGE | WS_EX_WINDOWEDGE | WS_EX_DLGMODALFRAME | WS_EX_STATICEDGE)
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, exstyle)
        user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED)

        qwin = QWindow.fromWinId(hwnd)
        container = QWidget.createWindowContainer(qwin, self.viewport)
        container.setFocusPolicy(Qt.NoFocus)  # Keep keyboard focus in FakeRemoteViewer for 0ms PersistentRFBKeyboard
        self.placeholder_lbl.hide()
        self.viewport_layout.addWidget(container)
        self.vnc_container = container
        self.overlay.raise_()

    def pick_and_upload(self):
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "Chọn Ảnh / Video / File gửi lên iPhone",
            "",
            "Ảnh & Video (*.jpg *.jpeg *.png *.heic *.gif *.webp *.mp4 *.mov *.m4v *.mkv *.avi *.webm);;Tất cả (*.*)",
        )
        if files:
            self.start_upload(files)

    def start_upload(self, paths: list[str]):
        if self.worker and self.worker.isRunning():
            self.status_lbl.setText("Đang gửi file khác, vui lòng chờ...")
            return
        host, port, is_usb = self.resolve_endpoint("media")
        if not host:
            return
        self.progress.setValue(0)
        self.progress.show()
        self.worker = UploadWorker(
            host=host,
            port=port,
            file_paths=paths,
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
        if fail == 0:
            self.status_lbl.setText(f"Đã gửi xong {ok} mục vào iPhone (Album: {self.upload_album or 'Gần đây'})")
            self.status_lbl.setStyleSheet("color: #3fb950; font-size: 11px; font-weight: 600;")
        else:
            self.status_lbl.setText(f"Hoàn tất: {ok} thành công, {fail} lỗi (xem ⚙ -> Nhật ký)")
            self.status_lbl.setStyleSheet("color: #f85149; font-size: 11px; font-weight: 600;")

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
        dlg = SetupDialog(self)
        dlg.exec()

    def closeEvent(self, event):
        self._drag_timer.stop()
        self._clip_pull_timer.stop()
        self.kbd_client.release_all()
        self.kbd_client.close()
        if hasattr(self, "overlay"):
            self.overlay.close()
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
