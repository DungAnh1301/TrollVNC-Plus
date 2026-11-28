import os
import sys
import time
import ctypes
import threading
import ctypes.wintypes as wt
import subprocess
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

# Reuse USB tunnel, scanner, upload/download workers from trollvnc_plus.py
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
GWL_STYLE = -16
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
WS_MINIMIZEBOX = 0x00020000
WS_MAXIMIZEBOX = 0x00010000
WS_SYSMENU = 0x00080000
VK_LBUTTON = 0x01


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
            # Prefer the actual VNC viewer window (not the connection dialog)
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

        # Tab 1: Transfer Settings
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

        # Tab 2: Photos on iPhone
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

        # Tab 3: Files on iPhone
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
            import urllib.parse
            url = f"{self.viewer.media_base_url()}/api/photo_download?{urllib.parse.urlencode({'id': item.data(Qt.UserRole)})}"
            self.viewer.start_download(url, dest)

    def _download_file(self):
        row = self.files_tbl.currentRow()
        if row < 0:
            return
        name = self.files_tbl.item(row, 0).text()
        dest, _ = QFileDialog.getSaveFileName(self, "Lưu Tệp", name)
        if dest:
            import urllib.parse
            url = f"{self.viewer.media_base_url()}/api/download?{urllib.parse.urlencode({'name': name})}"
            self.viewer.start_download(url, dest)


class FakeRemoteViewer(QMainWindow):
    """Single compact TightVNC-like window: embedded TightVNC Viewer + slim top bar + drag-and-drop."""

    ios_clip_received = Signal(str)

    def __init__(self):
        super().__init__()
        self.setWindowTitle("fakeRemote")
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
        self.worker = None
        self.scan_worker = None

        self._dragging_from_outside = False
        self._last_pushed_clip = ""
        self._last_ios_clip = ""
        self._suppress_pc_clip_event = False
        self._clip_poll_busy = False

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
                background-color: #161b22;
                color: #e6edf3;
                font-family: "Segoe UI", sans-serif;
                font-size: 12px;
            }
            QComboBox, QLineEdit, QTextEdit, QTableWidget {
                background-color: #0d1117;
                border: 1px solid #30363d;
                border-radius: 4px;
                padding: 3px 6px;
                color: #e6edf3;
            }
            QPushButton, QToolButton {
                background-color: #21262d;
                border: 1px solid #30363d;
                border-radius: 4px;
                padding: 3px 7px;
                color: #e6edf3;
                font-weight: 600;
            }
            QPushButton:hover, QToolButton:hover { background-color: #30363d; }
            QPushButton#PrimaryBtn { background-color: #238636; border-color: #2ea043; color: #fff; }
            QPushButton#AccentBtn { background-color: #1f6feb; border-color: #388bfd; color: #fff; }
            QProgressBar {
                border: 1px solid #30363d;
                border-radius: 3px;
                background: #0d1117;
                text-align: center;
                font-size: 10px;
                max-height: 14px;
            }
            QProgressBar::chunk { background-color: #238636; }
            QTabWidget::pane { border: 1px solid #30363d; border-radius: 4px; }
            QTabBar::tab {
                background-color: #21262d;
                color: #c9d1d9;
                padding: 6px 12px;
                border-top-left-radius: 4px;
                border-top-right-radius: 4px;
                margin-right: 2px;
            }
            QTabBar::tab:selected {
                background-color: #1f6feb;
                color: #ffffff;
                font-weight: 600;
            }
        """)

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # --- Slim Compact Toolbar (34px) ---
        tb_widget = QWidget()
        tb_widget.setFixedHeight(36)
        tb_widget.setStyleSheet("background-color: #21262d; border-bottom: 1px solid #30363d;")
        tb = QHBoxLayout(tb_widget)
        tb.setContentsMargins(6, 3, 6, 3)
        tb.setSpacing(5)

        self.dev_combo = QComboBox()
        self.dev_combo.setEditable(True)
        self.dev_combo.setMinimumWidth(80)
        self.dev_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.dev_combo.setMinimumContentsLength(10)
        self.dev_combo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.dev_combo.activated.connect(self._on_device_chosen)
        tb.addWidget(self.dev_combo, 1)

        self.scan_btn = QToolButton()
        self.scan_btn.setText("↻")
        self.scan_btn.setToolTip("Quét lại USB & Wi-Fi")
        self.scan_btn.clicked.connect(self.scan_devices)
        tb.addWidget(self.scan_btn)

        self.send_btn = QToolButton()
        self.send_btn.setText("📤")
        self.send_btn.setToolTip("Chọn Ảnh / Video / File gửi lên iPhone")
        self.send_btn.clicked.connect(self.pick_and_upload)
        tb.addWidget(self.send_btn)

        self.setup_btn = QToolButton()
        self.setup_btn.setText("⚙")
        self.setup_btn.setToolTip("Cài đặt Album, FFmpeg & Duyệt ảnh iPhone")
        self.setup_btn.clicked.connect(self.open_setup)
        tb.addWidget(self.setup_btn)

        root.addWidget(tb_widget)

        # --- Slim Status + Progress Strip (20px) ---
        st_widget = QWidget()
        st_widget.setFixedHeight(22)
        st_widget.setStyleSheet("background-color: #0d1117; border-bottom: 1px solid #21262d;")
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
        self.placeholder_lbl = QLabel("Đang kết nối TightVNC tới fakeRemote...\n\nKéo thả Ảnh / Video thẳng vào đây để gửi sang iPhone!")
        self.placeholder_lbl.setAlignment(Qt.AlignCenter)
        self.placeholder_lbl.setStyleSheet("color: #8b949e; font-size: 13px;")
        self.viewport_layout.addWidget(self.placeholder_lbl)
        root.addWidget(self.viewport, 1)

        # Top-level translucent Drop Overlay that floats above native TightVNC HWND
        self.overlay = DropOverlay(self)
        self.overlay.files_dropped.connect(self.start_upload)

    def _viewport_global_rect(self) -> QRect:
        return QRect(self.viewport.mapToGlobal(QPoint(0, 0)), self.viewport.size())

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
        self.usb_forwarders["vnc"] = USBPortForwarder(device_id, self.vnc_port)
        self.usb_forwarders["media"] = USBPortForwarder(device_id, self.media_port)
        self.active_usb_device_id = device_id

    def current_device(self) -> dict | None:
        idx = self.dev_combo.currentIndex()
        if idx >= 0:
            data = self.dev_combo.itemData(idx)
            if isinstance(data, dict) and self.dev_combo.currentText() == data.get("label"):
                return data
        text = self.dev_combo.currentText().strip()
        if not text:
            return None
        return {"mode": "wifi", "device_id": None, "ip": text.split()[0]}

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
        # Fetch albums in background-friendly way
        try:
            r = requests.get(f"{self.media_base_url()}/api/albums", timeout=2)
            self.cached_albums = r.json().get("albums", [])
        except Exception:
            pass

        tag = "USB siêu tốc" if is_usb else host
        self.setWindowTitle(f"fakeRemote ({tag}) - TightVNC Viewer")
        self.status_lbl.setText(f"Đã kết nối ({tag}) — Kéo thả ảnh/video vào màn hình để gửi")
        self.status_lbl.setStyleSheet("color: #3fb950; font-size: 11px; font-weight: 600;")
        self._embed_tightvnc(host, vnc_p)

    def _embed_tightvnc(self, host: str, port: int):
        exe = find_tightvnc()
        if not exe:
            QMessageBox.warning(self, "Thiếu TightVNC", "Không tìm thấy tvnviewer.exe trên máy.")
            return
        self._kill_vnc_proc()
        self.placeholder_lbl.show()
        self.vnc_proc = subprocess.Popen([exe, f"-host={host}", f"-port={port}", "-scale=auto"])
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

        # Strip TightVNC's own titlebar/frame so it blends seamlessly inside our single window
        style = user32.GetWindowLongW(hwnd, GWL_STYLE)
        style &= ~(WS_CAPTION | WS_THICKFRAME | WS_MINIMIZEBOX | WS_MAXIMIZEBOX | WS_SYSMENU)
        user32.SetWindowLongW(hwnd, GWL_STYLE, style)

        qwin = QWindow.fromWinId(hwnd)
        container = QWidget.createWindowContainer(qwin, self.viewport)
        container.setFocusPolicy(Qt.StrongFocus)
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
