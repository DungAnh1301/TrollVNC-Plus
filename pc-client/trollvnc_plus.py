import os
import sys
import json
import shutil
import tempfile
import subprocess
import urllib.parse
from pathlib import Path

import requests
from PySide6.QtCore import Qt, QThread, Signal, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QFont
from PySide6.QtWidgets import (
    QApplication,
    QMainWindow,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QComboBox,
    QCheckBox,
    QProgressBar,
    QTextEdit,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
    QFileDialog,
    QSplitter,
    QFrame,
    QMessageBox,
)
from PySide6.QtWebEngineWidgets import QWebEngineView

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".gif", ".webp", ".bmp", ".tif", ".tiff"}
IOS_VIDEO_EXTS = {".mp4", ".mov", ".m4v"}
CONVERTIBLE_VIDEO_EXTS = {".mkv", ".avi", ".webm", ".flv", ".wmv", ".ts", ".3gp"}
TIGHTVNC_PATHS = [
    r"C:\Program Files\TightVNC\tvnviewer.exe",
    r"C:\Program Files (x86)\TightVNC\tvnviewer.exe",
]


def find_ffmpeg() -> str | None:
    p = shutil.which("ffmpeg")
    if p:
        return p
    for cand in [r"C:\ffmpeg\bin\ffmpeg.exe", r"C:\Program Files\ffmpeg\bin\ffmpeg.exe"]:
        if os.path.isfile(cand):
            return cand
    return None


def find_tightvnc() -> str | None:
    for p in TIGHTVNC_PATHS:
        if os.path.isfile(p):
            return p
    return shutil.which("tvnviewer")


def format_bytes(num: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024:
            return f"{num:.1f} {unit}" if unit != "B" else f"{num} B"
        num /= 1024.0
    return f"{num:.1f} TB"


class StreamingFileReader:
    """File-like wrapper that reports upload progress in chunks."""

    def __init__(self, file_path: str, progress_cb):
        self._fp = open(file_path, "rb")
        self._total = os.path.getsize(file_path)
        self._sent = 0
        self._cb = progress_cb

    def __len__(self):
        return self._total

    def read(self, size: int = 65536) -> bytes:
        chunk = self._fp.read(size)
        if chunk:
            self._sent += len(chunk)
            if self._total > 0:
                self._cb(self._sent, self._total)
        return chunk

    def close(self):
        self._fp.close()


class UploadWorker(QThread):
    log_signal = Signal(str)
    progress_signal = Signal(int)
    done_signal = Signal(int, int)  # success_count, fail_count

    def __init__(
        self,
        base_url: str,
        file_paths: list[str],
        target: str,
        album: str,
        auto_convert_video: bool,
    ):
        super().__init__()
        self.base_url = base_url.rstrip("/")
        self.file_paths = file_paths
        self.target = target
        self.album = album.strip()
        self.auto_convert_video = auto_convert_video

    def _maybe_convert_video(self, path: str) -> tuple[str, bool]:
        """Returns (upload_path, is_temp_file)."""
        ext = Path(path).suffix.lower()
        want_photos = self.target == "photos" or (
            self.target == "auto" and (ext in CONVERTIBLE_VIDEO_EXTS)
        )
        if not (want_photos and self.auto_convert_video and ext in CONVERTIBLE_VIDEO_EXTS):
            return path, False

        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            self.log_signal.emit(f"[WARN] Không tìm thấy FFmpeg để chuyển {Path(path).name} sang MP4.")
            return path, False

        stem = Path(path).stem
        tmp_out = os.path.join(tempfile.gettempdir(), f"trollvnc_conv_{stem}.mp4")
        self.log_signal.emit(f"[FFmpeg] Đang chuyển {Path(path).name} -> MP4 (H.264/AAC) cho iOS Photos...")
        cmd = [
            ffmpeg,
            "-y",
            "-i",
            path,
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "22",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            tmp_out,
        ]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=0x08000000)
        if res.returncode == 0 and os.path.isfile(tmp_out):
            self.log_signal.emit(f"[FFmpeg] Chuyển đổi xong: {format_bytes(os.path.getsize(tmp_out))}")
            return tmp_out, True
        else:
            self.log_signal.emit(f"[FFmpeg] Lỗi chuyển đổi (mã {res.returncode}), gửi file gốc.")
            return path, False

    def run(self):
        ok_count = 0
        fail_count = 0
        total_files = len(self.file_paths)

        for idx, orig_path in enumerate(self.file_paths, start=1):
            if not os.path.isfile(orig_path):
                continue

            upload_path, is_temp = self._maybe_convert_video(orig_path)
            filename = Path(upload_path).name
            if is_temp:
                filename = Path(orig_path).stem + ".mp4"

            params = {"filename": filename, "target": self.target}
            if self.album:
                params["album"] = self.album

            url = f"{self.base_url}/api/upload?{urllib.parse.urlencode(params)}"
            file_size = os.path.getsize(upload_path)
            self.log_signal.emit(f"[{idx}/{total_files}] Đang gửi {filename} ({format_bytes(file_size)})...")
            self.progress_signal.emit(0)

            reader = StreamingFileReader(
                upload_path,
                lambda sent, total: self.progress_signal.emit(int(sent * 100 / total)),
            )
            try:
                resp = requests.post(
                    url,
                    data=reader,
                    headers={
                        "Content-Type": "application/octet-stream",
                        "Content-Length": str(file_size),
                    },
                    timeout=(10, 600),
                )
                try:
                    data = resp.json()
                except Exception:
                    data = {"ok": False, "error": resp.text[:300]}

                if resp.status_code == 200 and data.get("ok"):
                    ok_count += 1
                    dest = data.get("savedTo", "")
                    if dest == "photos":
                        alb = data.get("album") or "Gần đây (Recents)"
                        self.log_signal.emit(
                            f"  -> THÀNH CÔNG: Đã lưu vào Ảnh ({data.get('mediaType', 'media')}) | Album: {alb}"
                        )
                    else:
                        self.log_signal.emit(f"  -> THÀNH CÔNG: Đã lưu vào Tệp ({data.get('path', '')})")
                else:
                    fail_count += 1
                    self.log_signal.emit(f"  -> LỖI ({resp.status_code}): {data.get('error', 'Unknown error')}")
            except Exception as e:
                fail_count += 1
                self.log_signal.emit(f"  -> LỖI kết nối: {e}")
            finally:
                reader.close()
                if is_temp and os.path.exists(upload_path):
                    try:
                        os.remove(upload_path)
                    except OSError:
                        pass

        self.progress_signal.emit(100 if ok_count > 0 else 0)
        self.done_signal.emit(ok_count, fail_count)


class DownloadWorker(QThread):
    log_signal = Signal(str)
    progress_signal = Signal(int)
    done_signal = Signal(bool, str)

    def __init__(self, url: str, dest_path: str):
        super().__init__()
        self.url = url
        self.dest_path = dest_path

    def run(self):
        try:
            self.log_signal.emit(f"Đang tải về: {self.dest_path}...")
            with requests.get(self.url, stream=True, timeout=(10, 600)) as r:
                r.raise_for_status()
                total = int(r.headers.get("Content-Length", "0"))
                got = 0
                with open(self.dest_path, "wb") as f:
                    for chunk in r.iter_content(chunk_size=65536):
                        if chunk:
                            f.write(chunk)
                            got += len(chunk)
                            if total > 0:
                                self.progress_signal.emit(int(got * 100 / total))
            self.progress_signal.emit(100)
            self.done_signal.emit(True, self.dest_path)
        except Exception as e:
            self.done_signal.emit(False, str(e))


class DropZone(QFrame):
    files_dropped = Signal(list)

    def __init__(self):
        super().__init__()
        self.setAcceptDrops(True)
        self.setObjectName("DropZone")
        self.setMinimumHeight(96)
        layout = QVBoxLayout(self)
        self.label = QLabel(
            "Kéo & thả Ảnh / Video / File vào đây\n"
            "(Hỗ trợ nhiều file cùng lúc — Ảnh & Video tự động vào Album Ảnh trên iPhone)"
        )
        self.label.setAlignment(Qt.AlignCenter)
        self.label.setStyleSheet("color: #c9d1d9; font-size: 13px; border: none;")
        layout.addWidget(self.label)

    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            self.setStyleSheet(
                "#DropZone { border: 2px dashed #58a6ff; border-radius: 10px; background: #162436; }"
            )

    def dragLeaveEvent(self, event):
        self.setStyleSheet(
            "#DropZone { border: 2px dashed #30363d; border-radius: 10px; background: #161b22; }"
        )

    def dropEvent(self, event: QDropEvent):
        self.setStyleSheet(
            "#DropZone { border: 2px dashed #30363d; border-radius: 10px; background: #161b22; }"
        )
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            self.files_dropped.emit(paths)


class TrollVNCPlusWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("TrollVNC-Plus — Điều khiển iPhone & Truyền Ảnh/Video/File")
        self.resize(1260, 780)
        self.setAcceptDrops(True)
        self.worker: QThread | None = None

        self._apply_dark_theme()
        self._build_ui()

    def _apply_dark_theme(self):
        self.setStyleSheet("""
            QMainWindow, QWidget {
                background-color: #0d1117;
                color: #e6edf3;
                font-family: "Segoe UI", sans-serif;
                font-size: 13px;
            }
            QLineEdit, QComboBox, QTextEdit, QTableWidget {
                background-color: #161b22;
                border: 1px solid #30363d;
                border-radius: 6px;
                padding: 5px 8px;
                color: #e6edf3;
            }
            QPushButton {
                background-color: #21262d;
                border: 1px solid #30363d;
                border-radius: 6px;
                padding: 6px 12px;
                color: #e6edf3;
                font-weight: 600;
            }
            QPushButton:hover { background-color: #30363d; }
            QPushButton#PrimaryBtn {
                background-color: #238636;
                border-color: #2ea043;
                color: #ffffff;
            }
            QPushButton#PrimaryBtn:hover { background-color: #2ea043; }
            QPushButton#AccentBtn {
                background-color: #1f6feb;
                border-color: #388bfd;
                color: #ffffff;
            }
            QPushButton#AccentBtn:hover { background-color: #388bfd; }
            #DropZone {
                border: 2px dashed #30363d;
                border-radius: 10px;
                background: #161b22;
            }
            QProgressBar {
                border: 1px solid #30363d;
                border-radius: 6px;
                text-align: center;
                background: #161b22;
                height: 20px;
            }
            QProgressBar::chunk {
                background-color: #238636;
                border-radius: 5px;
            }
            QHeaderView::section {
                background-color: #161b22;
                color: #8b949e;
                padding: 5px;
                border: none;
                border-bottom: 1px solid #30363d;
            }
            QTabWidget::pane {
                border: 1px solid #30363d;
                border-radius: 6px;
            }
            QTabBar::tab {
                background: #161b22;
                color: #8b949e;
                padding: 7px 14px;
                border-top-left-radius: 6px;
                border-top-right-radius: 6px;
                margin-right: 2px;
            }
            QTabBar::tab:selected {
                background: #21262d;
                color: #e6edf3;
            }
        """)

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setSpacing(10)
        root.setContentsMargins(12, 12, 12, 12)

        # --- Top Bar ---
        bar = QHBoxLayout()
        bar.addWidget(QLabel("IP iPhone:"))
        self.ip_edit = QLineEdit("192.168.1.100")
        self.ip_edit.setFixedWidth(135)
        bar.addWidget(self.ip_edit)

        bar.addWidget(QLabel("VNC:"))
        self.vnc_port_edit = QLineEdit("5901")
        self.vnc_port_edit.setFixedWidth(60)
        bar.addWidget(self.vnc_port_edit)

        bar.addWidget(QLabel("Media:"))
        self.media_port_edit = QLineEdit("5910")
        self.media_port_edit.setFixedWidth(60)
        bar.addWidget(self.media_port_edit)

        bar.addWidget(QLabel("noVNC HTTP:"))
        self.http_port_edit = QLineEdit("5801")
        self.http_port_edit.setFixedWidth(60)
        bar.addWidget(self.http_port_edit)

        self.ping_btn = QPushButton("Kết nối & Tải dữ liệu")
        self.ping_btn.setObjectName("PrimaryBtn")
        self.ping_btn.clicked.connect(self.connect_and_refresh)
        bar.addWidget(self.ping_btn)

        self.tightvnc_btn = QPushButton("Mở TightVNC Viewer")
        self.tightvnc_btn.setObjectName("AccentBtn")
        self.tightvnc_btn.clicked.connect(self.open_tightvnc)
        bar.addWidget(self.tightvnc_btn)

        self.novnc_btn = QPushButton("Nhúng noVNC")
        self.novnc_btn.clicked.connect(self.load_novnc)
        bar.addWidget(self.novnc_btn)

        bar.addStretch()
        self.status_lbl = QLabel("Chưa kết nối")
        self.status_lbl.setStyleSheet("color: #f0883e; font-weight: 600;")
        bar.addWidget(self.status_lbl)
        root.addLayout(bar)

        # --- Main Splitter ---
        splitter = QSplitter(Qt.Horizontal)

        # Left: Embedded WebView (noVNC)
        left_panel = QWidget()
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 0, 0)

        self.webview = QWebEngineView()
        self.webview.setHtml(
            """
            <html><body style="background:#0d1117;color:#8b949e;font-family:'Segoe UI',sans-serif;
            display:flex;align-items:center;justify-content:center;height:95vh;margin:0;text-align:center;">
            <div>
                <h2 style="color:#e6edf3;margin-bottom:8px;">Màn hình điều khiển iPhone</h2>
                <p>1. Bấm <b>Mở TightVNC Viewer</b> để điều khiển siêu mượt bằng TightVNC gốc.<br/>
                2. Hoặc bật HTTP Port (vd: 5801) trong TrollVNC rồi bấm <b>Nhúng noVNC</b> để điều khiển ngay tại đây.</p>
                <p style="color:#58a6ff;">Bạn có thể kéo thả Ảnh / Video / File vào bất cứ đâu để gửi thẳng sang iPhone!</p>
            </div></body></html>
            """
        )
        left_layout.addWidget(self.webview, 1)
        splitter.addWidget(left_panel)

        # Right: Transfer & Browser Panel
        right_panel = QWidget()
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(6, 0, 0, 0)
        right_layout.setSpacing(8)

        # Drop zone
        self.drop_zone = DropZone()
        self.drop_zone.files_dropped.connect(self.start_upload)
        right_layout.addWidget(self.drop_zone)

        # Upload options
        opt_row1 = QHBoxLayout()
        opt_row1.addWidget(QLabel("Đích lưu:"))
        self.target_combo = QComboBox()
        self.target_combo.addItem("Tự động (Ảnh/Video -> Album Ảnh, khác -> Tệp)", "auto")
        self.target_combo.addItem("Album Ảnh (Photos)", "photos")
        self.target_combo.addItem("Thư mục Tệp (Downloads/TrollVNC)", "files")
        opt_row1.addWidget(self.target_combo, 1)
        right_layout.addLayout(opt_row1)

        opt_row2 = QHBoxLayout()
        opt_row2.addWidget(QLabel("Tên Album:"))
        self.album_combo = QComboBox()
        self.album_combo.setEditable(True)
        self.album_combo.addItem("")  # Recents only
        self.album_combo.addItem("PC Transfers")
        self.album_combo.setCurrentText("PC Transfers")
        opt_row2.addWidget(self.album_combo, 1)

        self.ffmpeg_chk = QCheckBox("Tự convert video bằng FFmpeg")
        self.ffmpeg_chk.setChecked(find_ffmpeg() is not None)
        opt_row2.addWidget(self.ffmpeg_chk)
        right_layout.addLayout(opt_row2)

        # Pick buttons
        btn_row = QHBoxLayout()
        pick_media_btn = QPushButton("Chọn Ảnh / Video gửi lên iPhone")
        pick_media_btn.setObjectName("PrimaryBtn")
        pick_media_btn.clicked.connect(self.pick_media)
        btn_row.addWidget(pick_media_btn)

        pick_file_btn = QPushButton("Chọn File bất kỳ")
        pick_file_btn.clicked.connect(self.pick_files)
        btn_row.addWidget(pick_file_btn)
        right_layout.addLayout(btn_row)

        # Progress bar
        self.progress = QProgressBar()
        self.progress.setValue(0)
        right_layout.addWidget(self.progress)

        # Tabs: Photos on iPhone / Files on iPhone / Log
        self.tabs = QTabWidget()

        # Tab 1: Photos on iPhone
        photos_tab = QWidget()
        p_layout = QVBoxLayout(photos_tab)
        p_btns = QHBoxLayout()
        refresh_p_btn = QPushButton("Tải lại Ảnh/Video trên iPhone")
        refresh_p_btn.clicked.connect(self.refresh_photos)
        dl_p_btn = QPushButton("Tải mục đang chọn về PC")
        dl_p_btn.setObjectName("AccentBtn")
        dl_p_btn.clicked.connect(self.download_selected_photo)
        p_btns.addWidget(refresh_p_btn)
        p_btns.addWidget(dl_p_btn)
        p_btns.addStretch()
        p_layout.addLayout(p_btns)

        self.photos_table = QTableWidget(0, 4)
        self.photos_table.setHorizontalHeaderLabels(["Tên", "Loại", "Kích thước", "Thời lượng"])
        self.photos_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.photos_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.photos_table.setEditTriggers(QTableWidget.NoEditTriggers)
        p_layout.addWidget(self.photos_table)
        self.tabs.addTab(photos_tab, "Ảnh/Video trên iPhone")

        # Tab 2: Files on iPhone
        files_tab = QWidget()
        f_layout = QVBoxLayout(files_tab)
        f_btns = QHBoxLayout()
        refresh_f_btn = QPushButton("Tải lại Tệp trên iPhone")
        refresh_f_btn.clicked.connect(self.refresh_files)
        dl_f_btn = QPushButton("Tải tệp đang chọn về PC")
        dl_f_btn.setObjectName("AccentBtn")
        dl_f_btn.clicked.connect(self.download_selected_file)
        f_btns.addWidget(refresh_f_btn)
        f_btns.addWidget(dl_f_btn)
        f_btns.addStretch()
        f_layout.addLayout(f_btns)

        self.files_table = QTableWidget(0, 2)
        self.files_table.setHorizontalHeaderLabels(["Tên tệp", "Dung lượng"])
        self.files_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.files_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.files_table.setEditTriggers(QTableWidget.NoEditTriggers)
        f_layout.addWidget(self.files_table)
        self.tabs.addTab(files_tab, "Tệp trên iPhone")

        # Tab 3: Log
        self.log_box = QTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setFont(QFont("Consolas", 10))
        self.tabs.addTab(self.log_box, "Nhật ký")

        right_layout.addWidget(self.tabs, 1)
        splitter.addWidget(right_panel)
        splitter.setSizes([580, 660])
        root.addWidget(splitter, 1)

    def media_base_url(self) -> str:
        ip = self.ip_edit.text().strip()
        port = self.media_port_edit.text().strip() or "5910"
        return f"http://{ip}:{port}"

    def log(self, msg: str):
        self.log_box.append(msg)

    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent):
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            self.start_upload(paths)

    def open_tightvnc(self):
        exe = find_tightvnc()
        if not exe:
            QMessageBox.warning(self, "Không tìm thấy TightVNC", "Không tìm thấy tvnviewer.exe trên máy.")
            return
        ip = self.ip_edit.text().strip()
        port = self.vnc_port_edit.text().strip() or "5901"
        subprocess.Popen([exe, f"{ip}::{port}"])
        self.log(f"[VNC] Đã mở TightVNC Viewer -> {ip}::{port}")

    def load_novnc(self):
        ip = self.ip_edit.text().strip()
        port = self.http_port_edit.text().strip() or "5801"
        url = f"http://{ip}:{port}/vnc.html?autoconnect=1&resize=scale"
        self.webview.load(QUrl(url))
        self.log(f"[noVNC] Đang tải {url}")

    def connect_and_refresh(self):
        url = f"{self.media_base_url()}/api/ping"
        try:
            r = requests.get(url, timeout=4)
            data = r.json()
            if data.get("ok"):
                self.status_lbl.setText(f"Đã kết nối ({self.ip_edit.text().strip()})")
                self.status_lbl.setStyleSheet("color: #3fb950; font-weight: 600;")
                self.log(
                    f"[PING] OK | VNC:{data.get('vncPort')} | Media:{data.get('mediaPort')} | "
                    f"PhotosAuth:{data.get('photosAuth')} | UID:{data.get('uid')}"
                )
                self.refresh_albums()
                self.refresh_photos()
                self.refresh_files()
            else:
                raise RuntimeError(data)
        except Exception as e:
            self.status_lbl.setText("Lỗi kết nối")
            self.status_lbl.setStyleSheet("color: #f85149; font-weight: 600;")
            self.log(f"[PING] Không kết nối được tới {url}: {e}")

    def refresh_albums(self):
        try:
            r = requests.get(f"{self.media_base_url()}/api/albums", timeout=5)
            albums = r.json().get("albums", [])
            current = self.album_combo.currentText()
            self.album_combo.clear()
            self.album_combo.addItem("")
            self.album_combo.addItem("PC Transfers")
            for a in albums:
                if a not in ("", "PC Transfers"):
                    self.album_combo.addItem(a)
            self.album_combo.setCurrentText(current)
        except Exception as e:
            self.log(f"[Albums] Lỗi: {e}")

    def refresh_photos(self):
        try:
            r = requests.get(f"{self.media_base_url()}/api/photos?limit=50", timeout=10)
            items = r.json().get("photos", [])
            self.photos_table.setRowCount(len(items))
            for row, it in enumerate(items):
                name_item = QTableWidgetItem(it.get("filename", ""))
                name_item.setData(Qt.UserRole, it.get("id", ""))
                self.photos_table.setItem(row, 0, name_item)
                self.photos_table.setItem(row, 1, QTableWidgetItem(it.get("type", "")))
                self.photos_table.setItem(
                    row, 2, QTableWidgetItem(f"{it.get('width', 0)}x{it.get('height', 0)}")
                )
                dur = it.get("duration", 0)
                self.photos_table.setItem(row, 3, QTableWidgetItem(f"{dur:.1f}s" if dur else "-"))
        except Exception as e:
            self.log(f"[Photos] Lỗi: {e}")

    def refresh_files(self):
        try:
            r = requests.get(f"{self.media_base_url()}/api/files", timeout=5)
            items = r.json().get("files", [])
            self.files_table.setRowCount(len(items))
            for row, it in enumerate(items):
                self.files_table.setItem(row, 0, QTableWidgetItem(it.get("name", "")))
                self.files_table.setItem(row, 1, QTableWidgetItem(format_bytes(int(it.get("size", 0)))))
        except Exception as e:
            self.log(f"[Files] Lỗi: {e}")

    def pick_media(self):
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "Chọn Ảnh / Video",
            "",
            "Ảnh & Video (*.jpg *.jpeg *.png *.heic *.gif *.webp *.mp4 *.mov *.m4v *.mkv *.avi *.webm);;Tất cả (*.*)",
        )
        if files:
            self.start_upload(files)

    def pick_files(self):
        files, _ = QFileDialog.getOpenFileNames(self, "Chọn File", "", "Tất cả (*.*)")
        if files:
            self.start_upload(files)

    def start_upload(self, paths: list[str]):
        if self.worker and self.worker.isRunning():
            QMessageBox.information(self, "Đang truyền", "Vui lòng đợi tác vụ hiện tại hoàn tất.")
            return
        self.tabs.setCurrentWidget(self.log_box)
        self.worker = UploadWorker(
            base_url=self.media_base_url(),
            file_paths=paths,
            target=self.target_combo.currentData(),
            album=self.album_combo.currentText(),
            auto_convert_video=self.ffmpeg_chk.isChecked(),
        )
        self.worker.log_signal.connect(self.log)
        self.worker.progress_signal.connect(self.progress.setValue)
        self.worker.done_signal.connect(self._on_upload_done)
        self.worker.start()

    def _on_upload_done(self, ok: int, fail: int):
        self.log(f"=== Hoàn tất truyền: {ok} thành công, {fail} lỗi ===")
        if ok > 0:
            self.refresh_photos()
            self.refresh_files()

    def download_selected_photo(self):
        row = self.photos_table.currentRow()
        if row < 0:
            return
        item = self.photos_table.item(row, 0)
        asset_id = item.data(Qt.UserRole)
        filename = item.text()
        dest, _ = QFileDialog.getSaveFileName(self, "Lưu Ảnh/Video", filename)
        if not dest:
            return
        url = f"{self.media_base_url()}/api/photo_download?{urllib.parse.urlencode({'id': asset_id})}"
        self._start_download(url, dest)

    def download_selected_file(self):
        row = self.files_table.currentRow()
        if row < 0:
            return
        filename = self.files_table.item(row, 0).text()
        dest, _ = QFileDialog.getSaveFileName(self, "Lưu Tệp", filename)
        if not dest:
            return
        url = f"{self.media_base_url()}/api/download?{urllib.parse.urlencode({'name': filename})}"
        self._start_download(url, dest)

    def _start_download(self, url: str, dest: str):
        if self.worker and self.worker.isRunning():
            return
        self.tabs.setCurrentWidget(self.log_box)
        self.worker = DownloadWorker(url, dest)
        self.worker.log_signal.connect(self.log)
        self.worker.progress_signal.connect(self.progress.setValue)
        self.worker.done_signal.connect(
            lambda ok, info: self.log(f"-> {'Tải xong: ' if ok else 'Lỗi tải: '}{info}")
        )
        self.worker.start()


def main():
    app = QApplication(sys.argv)
    win = TrollVNCPlusWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
