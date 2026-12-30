import os
import re
import sys
import json
import time
import struct
import socket
import shutil
import plistlib
import tempfile
import threading
import subprocess
import http.client
import urllib.parse
import concurrent.futures
from pathlib import Path

import requests
from diagnostic_log import diag, diag_exception, device_tag, new_session_id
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
try:
    from PySide6.QtWebEngineWidgets import QWebEngineView
except ImportError:
    QWebEngineView = None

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
    # 1. Check bundled vnc_core.exe inside PyInstaller portable package
    base_dirs = []
    if getattr(sys, "frozen", False):
        base_dirs.append(Path(sys.executable).resolve().parent)
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            base_dirs.append(Path(meipass))
    base_dirs.append(Path(__file__).resolve().parent)
    for d in base_dirs:
        for name in ("vnc_core.exe", "tvnviewer.exe"):
            cand = d / name
            if cand.is_file():
                return str(cand)
    # 2. Fallback to installed TightVNC on system
    for p in TIGHTVNC_PATHS:
        if os.path.isfile(p):
            return p
    return shutil.which("tvnviewer")


def format_bytes(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024:
            return f"{num:.1f} {unit}" if unit != "B" else f"{int(num)} B"
        num /= 1024.0
    return f"{num:.1f} TB"


# ---------------------------------------------------------------------------
# Direct USB (usbmuxd) support — zero external dependencies
# ---------------------------------------------------------------------------

def _usbmux_rpc(payload_dict: dict, timeout: float = 3.0) -> tuple[socket.socket, dict]:
    rpc_id = new_session_id("mux")
    started = time.perf_counter()
    fields = {
        "rpc_id": rpc_id,
        "message_type": payload_dict.get("MessageType"),
        "device_id": payload_dict.get("DeviceID"),
        "remote_port": socket.ntohs(payload_dict["PortNumber"]) if "PortNumber" in payload_dict else None,
        "timeout_s": timeout,
    }
    diag("usbmux.rpc.start", level="DEBUG", **fields)
    try:
        result = _usbmux_rpc_impl(payload_dict, timeout)
    except Exception as exc:
        diag_exception("usbmux.rpc.error", exc, elapsed_ms=round((time.perf_counter() - started) * 1000, 1), **fields)
        raise
    diag("usbmux.rpc.complete", level="DEBUG",
         result_code=result[1].get("Number") if isinstance(result[1], dict) else None,
         elapsed_ms=round((time.perf_counter() - started) * 1000, 1), **fields)
    return result


def _usbmux_rpc_impl(payload_dict: dict, timeout: float = 3.0) -> tuple[socket.socket, dict]:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    s.connect(("127.0.0.1", 27015))
    payload = plistlib.dumps(payload_dict)
    s.sendall(struct.pack("<IIII", 16 + len(payload), 1, 8, 1) + payload)
    rhdr = b""
    while len(rhdr) < 16:
        chunk = s.recv(16 - len(rhdr))
        if not chunk:
            s.close()
            raise ConnectionError("usbmuxd closed")
        rhdr += chunk
    rlen, _, _, _ = struct.unpack("<IIII", rhdr)
    body = b""
    while len(body) < rlen - 16:
        chunk = s.recv(rlen - 16 - len(body))
        if not chunk:
            break
        body += chunk
    return s, plistlib.loads(body)


def usbmux_list_usb_devices() -> list[dict]:
    try:
        s, resp = _usbmux_rpc(
            {"MessageType": "ListDevices", "ClientVersionString": "fakeRemote", "ProgName": "fakeRemote"},
            timeout=2.0,
        )
        s.close()
        out = []
        for dev in resp.get("DeviceList", []):
            props = dev.get("Properties", {})
            if props.get("ConnectionType") == "USB":
                out.append(
                    {
                        "device_id": dev.get("DeviceID", props.get("DeviceID")),
                        "udid": props.get("SerialNumber") or props.get("UDID") or str(dev.get("DeviceID")),
                    }
                )
        diag("usbmux.list.complete", level="DEBUG", device_count=len(out),
             devices=[{"device_id": d.get("device_id"), "device_tag": device_tag(d.get("udid"))} for d in out])
        return out
    except Exception as exc:
        diag_exception("usbmux.list.error", exc)
        return []


def usbmux_connect_device(device_id: int, remote_port: int, timeout: float = 4.0) -> socket.socket:
    s, resp = _usbmux_rpc(
        {
            "MessageType": "Connect",
            "DeviceID": device_id,
            "PortNumber": socket.htons(remote_port),
            "ClientVersionString": "fakeRemote",
            "ProgName": "fakeRemote",
        },
        timeout=timeout,
    )
    if resp.get("Number", -1) != 0:
        diag("usbmux.connect.rejected", level="WARNING", device_id=device_id, remote_port=remote_port,
             result_code=resp.get("Number", -1))
        s.close()
        raise ConnectionRefusedError(f"usbmuxd connect port {remote_port} failed: {resp}")
    s.settimeout(None)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 512 * 1024)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 512 * 1024)
    except OSError as exc:
        diag("usbmux.connect.socket_option_error", level="DEBUG", device_id=device_id,
             remote_port=remote_port, error_type=type(exc).__name__, errno=exc.errno)
    diag("usbmux.connect.complete", level="DEBUG", device_id=device_id, remote_port=remote_port)
    return s


class USBPortForwarder:
    """Forwards a local 127.0.0.1:<local_port> TCP listener directly to iPhone via USB usbmuxd."""

    def __init__(self, device_id: int, remote_port: int, rfb_fix_ctrl: bool = False, udid: str | None = None):
        self._diag_id = new_session_id("forward")
        self._diag_started = time.perf_counter()
        self.device_id = device_id
        self.udid = udid
        self.remote_port = remote_port
        self.rfb_fix_ctrl = rfb_fix_ctrl
        self._stop = threading.Event()
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self.local_port: int = self._srv.getsockname()[1]
        self._srv.listen(32)
        self._srv.settimeout(1.0)
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        diag("usb.forwarder.open", forwarder_id=self._diag_id, device_id=self.device_id,
             device_tag=device_tag(self.udid), local_port=self.local_port, remote_port=self.remote_port,
             rfb_fix_ctrl=self.rfb_fix_ctrl)
        self._thread.start()

    @staticmethod
    def _recv_exact(sock: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                return bytes(buf)
            buf.extend(chunk)
        return bytes(buf)

    def _pipe(self, src: socket.socket, dst: socket.socket, pipe_id: str | None = None, direction: str = "unknown"):
        buf = bytearray(262144)
        view = memoryview(buf)
        total_bytes = 0
        started = time.perf_counter()
        reason = "stopped"
        try:
            while not self._stop.is_set():
                n = src.recv_into(view)
                if n <= 0:
                    reason = "eof"
                    break
                dst.sendall(view[:n])
                total_bytes += n
        except OSError as exc:
            reason = "socket_error"
            diag_exception("usb.pipe.error", exc, forwarder_id=self._diag_id, pipe_id=pipe_id,
                           direction=direction, bytes_forwarded=total_bytes, stopping=self._stop.is_set())
        finally:
            diag("usb.pipe.complete", forwarder_id=self._diag_id, pipe_id=pipe_id, direction=direction,
                 bytes_forwarded=total_bytes, reason=reason, elapsed_ms=round((time.perf_counter() - started) * 1000, 1))
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def _pipe_rfb_client_to_server(self, cfd: socket.socket, ufd: socket.socket, pipe_id: str | None = None, direction: str = "client_to_device"):
        """
        Pass RFB client->server stream while fixing Windows TightVNC Ctrl+A..Z control codes
        (keysym 0x01..0x1A -> 'a'..'z') and suppressing legacy Latin-1 ClientCutText
        so our instant UTF-8 USB clipboard is never overwritten.
        """
        total_bytes = 0
        suppressed_bytes = 0
        started = time.perf_counter()

        def send(data):
            nonlocal total_bytes
            ufd.sendall(data)
            total_bytes += len(data)

        try:
            # 1. Client ProtocolVersion (12 bytes: "RFB 003.008\n")
            ver = self._recv_exact(cfd, 12)
            if len(ver) < 12:
                return
            send(ver)

            # 2. Security type selection (1 byte)
            sec = self._recv_exact(cfd, 1)
            if len(sec) < 1:
                return
            send(sec)
            sec_type = sec[0]
            if sec_type == 2:
                chal = self._recv_exact(cfd, 16)
                if len(chal) < 16:
                    return
                send(chal)
            elif sec_type != 1:
                self._pipe(cfd, ufd, pipe_id, direction)
                return

            # 3. ClientInit (1 byte)
            cinit = self._recv_exact(cfd, 1)
            if len(cinit) < 1:
                return
            send(cinit)

            # 4. RFB Client -> Server message loop
            while not self._stop.is_set():
                hdr = self._recv_exact(cfd, 1)
                if not hdr:
                    break
                mtype = hdr[0]
                if mtype == 0:
                    rest = self._recv_exact(cfd, 19)
                    if len(rest) < 19:
                        break
                    send(hdr + rest)
                elif mtype == 2:
                    sub = self._recv_exact(cfd, 3)
                    if len(sub) < 3:
                        break
                    count = struct.unpack(">H", sub[1:3])[0]
                    encs = self._recv_exact(cfd, count * 4)
                    if len(encs) < count * 4:
                        break
                    send(hdr + sub + encs)
                elif mtype == 3:
                    rest = self._recv_exact(cfd, 9)
                    if len(rest) < 9:
                        break
                    send(hdr + rest)
                elif mtype == 4:
                    rest = self._recv_exact(cfd, 7)
                    if len(rest) < 7:
                        break
                    down = rest[0]
                    ks = struct.unpack(">I", rest[3:7])[0]
                    if 0x01 <= ks <= 0x1A:
                        new_ks = ord("a") + (ks - 1)
                        send(struct.pack(">BBHI", 4, down, 0, new_ks))
                    else:
                        send(hdr + rest)
                elif mtype == 5:
                    rest = self._recv_exact(cfd, 5)
                    if len(rest) < 5:
                        break
                    send(hdr + rest)
                elif mtype == 6:
                    sub = self._recv_exact(cfd, 7)
                    if len(sub) < 7:
                        break
                    length = struct.unpack(">I", sub[3:7])[0]
                    if length > 0:
                        _ = self._recv_exact(cfd, length)
                        suppressed_bytes += len(_)
                else:
                    send(hdr)
                    self._pipe(cfd, ufd, pipe_id, direction)
                    return
        except OSError as exc:
            diag_exception("usb.rfb_pipe.error", exc, forwarder_id=self._diag_id, pipe_id=pipe_id,
                           bytes_forwarded=total_bytes, stopping=self._stop.is_set())
        finally:
            diag("usb.rfb_pipe.complete", forwarder_id=self._diag_id, pipe_id=pipe_id, direction=direction,
                 bytes_forwarded=total_bytes, suppressed_clipboard_bytes=suppressed_bytes,
                 elapsed_ms=round((time.perf_counter() - started) * 1000, 1))
            try:
                ufd.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def _handle_client(self, cfd: socket.socket):
        pipe_id = new_session_id("pipe")
        started = time.perf_counter()
        diag("usb.forwarder.client.open", forwarder_id=self._diag_id, pipe_id=pipe_id,
             device_id=self.device_id, device_tag=device_tag(self.udid),
             local_port=self.local_port, remote_port=self.remote_port)
        try:
            self._handle_client_impl(cfd, pipe_id)
        except Exception as exc:
            diag_exception("usb.forwarder.client.error", exc, forwarder_id=self._diag_id, pipe_id=pipe_id)
            raise
        finally:
            diag("usb.forwarder.client.close", forwarder_id=self._diag_id, pipe_id=pipe_id,
                 elapsed_ms=round((time.perf_counter() - started) * 1000, 1))

    def _handle_client_impl(self, cfd: socket.socket, pipe_id: str):
        cfd.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            cfd.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 512 * 1024)
            cfd.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 512 * 1024)
        except OSError:
            pass
        try:
            ufd = usbmux_connect_device(self.device_id, self.remote_port)
        except Exception as exc:
            diag_exception("usb.forwarder.connect.error", exc, forwarder_id=self._diag_id, pipe_id=pipe_id,
                           device_id=self.device_id, device_tag=device_tag(self.udid), remote_port=self.remote_port)
            # USB device_id can change after cable wiggle/replug/sleep -> auto-refresh by UDID
            ufd = None
            usb_devs = usbmux_list_usb_devices()
            cand = None
            if self.udid:
                for d in usb_devs:
                    if d.get("udid") == self.udid:
                        cand = d
                        break
            elif usb_devs:
                # Only unbound clients may fall back to the first phone.
                cand = usb_devs[0]
                diag("usb.forwarder.fallback_first_device", level="WARNING", forwarder_id=self._diag_id,
                     pipe_id=pipe_id, expected_device_tag=device_tag(self.udid),
                     selected_device_tag=device_tag(cand.get("udid")), selected_device_id=cand.get("device_id"),
                     candidate_count=len(usb_devs), remote_port=self.remote_port)
            if cand and cand.get("device_id") is not None:
                diag("usb.forwarder.device_refresh", forwarder_id=self._diag_id, pipe_id=pipe_id,
                     previous_device_id=self.device_id, device_id=cand["device_id"],
                     device_tag=device_tag(cand.get("udid")), remote_port=self.remote_port)
                self.device_id = cand["device_id"]
                try:
                    ufd = usbmux_connect_device(self.device_id, self.remote_port)
                except Exception as exc:
                    diag_exception("usb.forwarder.retry.error", exc, forwarder_id=self._diag_id, pipe_id=pipe_id,
                                   device_id=self.device_id, remote_port=self.remote_port)
                    ufd = None
            if ufd is None:
                diag("usb.forwarder.client.no_device", level="WARNING", forwarder_id=self._diag_id,
                     expected_device_tag=device_tag(self.udid), target_missing=bool(self.udid and cand is None),
                     pipe_id=pipe_id, candidate_count=len(usb_devs), remote_port=self.remote_port)
                cfd.close()
                return
        c2s = self._pipe_rfb_client_to_server if self.rfb_fix_ctrl else self._pipe
        t1 = threading.Thread(target=c2s, args=(cfd, ufd, pipe_id, "client_to_device"), daemon=True)
        t2 = threading.Thread(target=self._pipe, args=(ufd, cfd, pipe_id, "device_to_client"), daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        cfd.close()
        ufd.close()

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                cfd, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError as exc:
                if not self._stop.is_set():
                    diag_exception("usb.forwarder.accept.error", exc, forwarder_id=self._diag_id)
                break
            threading.Thread(target=self._handle_client, args=(cfd,), daemon=True).start()

    def close(self):
        diag("usb.forwarder.close", forwarder_id=self._diag_id, device_id=self.device_id,
             device_tag=device_tag(self.udid), local_port=self.local_port, remote_port=self.remote_port,
             already_stopping=self._stop.is_set(), elapsed_ms=round((time.perf_counter() - self._diag_started) * 1000, 1))
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Workers
# ---------------------------------------------------------------------------

_PHPHOTOS_ERROR_VI = {
    3305: "Bộ nhớ iPhone đã đầy — hãy xóa bớt video/ảnh và dọn sạch mục 'Đã xóa gần đây' trong Ảnh rồi gửi lại",
    3300: "Định dạng ảnh/video không hợp lệ hoặc bị hỏng — iOS Photos không đọc được file này",
    3301: "Tài nguyên ảnh/video trên iPhone tạm không khả dụng (thử gửi lại hoặc khởi động lại iPhone)",
    3302: "Yêu cầu lưu vào Ảnh iPhone không hợp lệ",
    3303: "Quyền truy cập Ảnh trên iPhone bị giới hạn (kiểm tra Cài đặt → Thời gian sử dụng)",
    3304: "Chưa cấp quyền Ảnh cho fakeRemote trên iPhone (Cài đặt → Quyền riêng tư → Ảnh → Truy cập đầy đủ)",
    3306: "Thư viện Ảnh iPhone gặp lỗi khi xử lý nhiều tác vụ cùng lúc — hãy thử gửi lại",
    3311: "iPhone yêu cầu kết nối mạng (iCloud Photos) để hoàn tất lưu ảnh/video",
    3072: "Thao tác lưu vào Ảnh đã bị hủy trên iPhone",
    3105: "Thư viện Ảnh iPhone không hỗ trợ thay đổi này — thử gửi lại",
    3106: "Thao tác lưu vào Ảnh iPhone bị gián đoạn — thử gửi lại",
    3111: "Thư viện Ảnh iPhone đang bận — thử gửi lại sau vài giây",
    -1: "Lỗi nội bộ Ảnh iOS (video không tương thích codec hoặc iPhone đầy bộ nhớ/quá tải — kiểm tra dung lượng trống hoặc thử khởi động lại iPhone)",
}

_HTTP_STATUS_VI = {
    400: "Yêu cầu không hợp lệ hoặc file truyền chưa trọn vẹn",
    401: "Không có quyền truy cập dịch vụ trên iPhone",
    403: "Bị từ chối quyền truy cập trên iPhone",
    404: "Không tìm thấy API trên iPhone (hãy kiểm tra bản fakeRemote trên iPhone)",
    413: "File quá lớn vượt giới hạn nhận của máy chủ",
    415: "Định dạng file không được Ảnh iPhone hỗ trợ (chỉ hỗ trợ jpg, png, heic, mp4, mov)",
    500: "Lỗi xử lý trên iPhone",
    503: "Dịch vụ trên iPhone đang bận — thử lại sau vài giây",
}


def translate_error_vi(raw_err: str | Exception, status_code: int | None = None) -> str:
    """Translate iOS PhotoKit / HTTP / USB / socket errors into clear Vietnamese."""
    msg = str(raw_err or "").strip()
    low = msg.lower()

    # 1. iOS PHPhotosErrorDomain codes
    m_ph = re.search(r"PHPhotosErrorDomain\s+error\s+(-?\d+)", msg, re.IGNORECASE)
    if m_ph:
        code = int(m_ph.group(1))
        desc = _PHPHOTOS_ERROR_VI.get(
            code,
            f"Lỗi Thư viện Ảnh iOS (mã {code}) — kiểm tra dung lượng trống, quyền Ảnh hoặc định dạng file",
        )
        return f"{desc} [PHPhotos {code}]"

    # 2. iOS NSCocoaErrorDomain / POSIX disk full
    if (
        "no space left on device" in low
        or "enospc" in low
        or re.search(r"NSCocoaErrorDomain\s+error\s+640", msg, re.IGNORECASE)
    ):
        return "Bộ nhớ iPhone đã đầy hoàn toàn — hãy xóa bớt video/ảnh và dọn mục 'Đã xóa gần đây'"

    # 3. iOS MediaTransferServer specific messages
    if "incomplete upload stream" in low:
        return "Đường truyền bị ngắt giữa chừng trước khi gửi xong file (kiểm tra cáp USB / Wi-Fi)"
    if "not supported by ios photos" in low or "unsupported media type" in low:
        return "Định dạng file không được Ảnh iPhone hỗ trợ (chỉ hỗ trợ jpg, png, heic, mp4, mov)"
    if "not authorized" in low or "authorization" in low or "permission denied" in low:
        return "Chưa cấp quyền truy cập Ảnh cho fakeRemote trên iPhone (Cài đặt → Quyền riêng tư → Ảnh → Truy cập đầy đủ)"
    if "phphotolibrary save failed" in low:
        return "Không thể lưu vào Thư viện Ảnh iPhone (kiểm tra dung lượng trống và quyền truy cập Ảnh)"
    if "failed to create temp" in low or "failed to move" in low:
        return "iPhone không ghi được file tạm (khả năng cao bộ nhớ iPhone đã đầy)"

    # 4. Windows / Python / USB / Socket network errors
    if isinstance(raw_err, FileNotFoundError) or "no such file" in low or "cannot find the file" in low:
        return "Không tìm thấy file nguồn trên PC (file có thể đã bị xóa hoặc di chuyển)"
    if isinstance(raw_err, PermissionError) or "being used by another process" in low or "access is denied" in low:
        return "File trên PC đang bị ứng dụng khác khóa (ví dụ CapCut chưa xuất xong)"
    if (
        isinstance(raw_err, (ConnectionResetError, http.client.RemoteDisconnected))
        or "10054" in low
        or "connection reset" in low
        or "remotedisconnected" in low
    ):
        return "Kết nối tới iPhone bị ngắt đột ngột (lỏng cáp USB hoặc app fakeRemote trên iPhone bị đóng)"
    if isinstance(raw_err, ConnectionRefusedError) or "10061" in low or "connection refused" in low:
        return "Không kết nối được tới iPhone — hãy mở lại app fakeRemote trên iPhone"
    if isinstance(raw_err, (TimeoutError, socket.timeout)) or "timed out" in low:
        return "Quá thời gian chờ iPhone phản hồi (kiểm tra cáp USB / mạng hoặc iPhone đang bị treo)"
    if (
        isinstance(raw_err, (ConnectionAbortedError, BrokenPipeError))
        or "10053" in low
        or "broken pipe" in low
        or "connection aborted" in low
    ):
        return "Đường truyền bị hủy giữa chừng (kiểm tra cáp USB hoặc Wi-Fi)"
    if "usbmux" in low or "27015" in low:
        return "Chưa nhận cổng USB iPhone (kiểm tra cáp USB và dịch vụ Apple Mobile Device / iTunes)"

    # 5. Fallback by HTTP status code
    if status_code is not None and status_code in _HTTP_STATUS_VI:
        base = _HTTP_STATUS_VI[status_code]
        return f"{base} ({msg})" if msg and msg.lower() != "unknown error" else base

    return msg or "Lỗi không xác định"


class UploadWorker(QThread):
    log_signal = Signal(str)
    progress_signal = Signal(int)
    done_signal = Signal(int, int)

    def __init__(
        self,
        host: str,
        port: int,
        file_paths: list[str],
        target: str,
        album: str,
        auto_convert_video: bool,
        via_usb: bool = False,
    ):
        super().__init__()
        self.host = host
        self.port = port
        self.file_paths = file_paths
        self.target = target
        self.album = album.strip()
        self.auto_convert_video = auto_convert_video
        self.via_usb = via_usb
        self.last_error_vi = ""
        self._diag_id = new_session_id("upload")
        self._diag_file_index = 0

    def _maybe_convert_video(self, path: str) -> tuple[str, bool]:
        ext = Path(path).suffix.lower()
        want_photos = self.target == "photos" or (self.target == "auto" and (ext in CONVERTIBLE_VIDEO_EXTS))
        if not (want_photos and self.auto_convert_video and ext in CONVERTIBLE_VIDEO_EXTS):
            return path, False

        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            diag("upload.convert.unavailable", level="WARNING", upload_id=self._diag_id,
                 file_index=self._diag_file_index, extension=ext)
            self.log_signal.emit(f"[WARN] Không tìm thấy FFmpeg để chuyển {Path(path).name} sang MP4.")
            return path, False

        stem = Path(path).stem
        tmp_out = os.path.join(tempfile.gettempdir(), f"fakeremote_conv_{stem}.mp4")
        self.log_signal.emit(f"[FFmpeg] Đang chuyển {Path(path).name} -> MP4 (H.264/AAC)...")
        cmd = [
            ffmpeg, "-y", "-i", path,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
            tmp_out,
        ]
        convert_started = time.perf_counter()
        diag("upload.convert.start", upload_id=self._diag_id, file_index=self._diag_file_index, extension=ext)
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=0x08000000)
        diag("upload.convert.complete", level="INFO" if res.returncode == 0 else "WARNING",
             upload_id=self._diag_id, file_index=self._diag_file_index, return_code=res.returncode,
             output_exists=os.path.isfile(tmp_out), elapsed_ms=round((time.perf_counter() - convert_started) * 1000, 1))
        if res.returncode == 0 and os.path.isfile(tmp_out):
            self.log_signal.emit(f"[FFmpeg] Xong: {format_bytes(os.path.getsize(tmp_out))}")
            return tmp_out, True
        self.log_signal.emit(f"[FFmpeg] Lỗi chuyển đổi (mã {res.returncode}), gửi file gốc.")
        return path, False

    def _stream_upload(self, upload_path: str, filename: str) -> tuple[int, dict, float]:
        request_id = new_session_id("upload_http")
        started = time.perf_counter()
        fields = {"upload_id": self._diag_id, "request_id": request_id,
                  "file_index": self._diag_file_index, "host": self.host, "port": self.port,
                  "endpoint": "/api/upload", "via_usb": self.via_usb, "target": self.target}
        diag("upload.http.start", **fields)
        try:
            result = self._stream_upload_impl(upload_path, filename)
        except Exception as exc:
            diag_exception("upload.http.error", exc,
                           elapsed_ms=round((time.perf_counter() - started) * 1000, 1), **fields)
            raise
        status, data, bps = result
        response_ok = bool(data.get("ok")) if isinstance(data, dict) else False
        diag("upload.http.complete", level="INFO" if status == 200 and response_ok else "WARNING",
             status=status, response_ok=response_ok, bytes_per_s=round(bps),
             elapsed_ms=round((time.perf_counter() - started) * 1000, 1), **fields)
        return result

    def _stream_upload_impl(self, upload_path: str, filename: str) -> tuple[int, dict, float]:
        params = {"filename": filename, "target": self.target}
        if self.album:
            params["album"] = self.album
        req_path = f"/api/upload?{urllib.parse.urlencode(params)}"
        file_size = os.path.getsize(upload_path)

        t0 = time.perf_counter()
        conn = http.client.HTTPConnection(self.host, self.port, timeout=600)
        conn.connect()
        try:
            conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 512 * 1024)
        except OSError:
            pass

        conn.putrequest("POST", req_path)
        conn.putheader("Content-Type", "application/octet-stream")
        conn.putheader("Content-Length", str(file_size))
        conn.putheader("Connection", "close")
        conn.endheaders()

        sent = 0
        chunk_size = 128 * 1024  # 128 KB chunks: saturates USB while staying gentle on usbmuxd buffers
        last_pct = -1
        send_err = None
        with open(upload_path, "rb") as fp:
            while True:
                data = fp.read(chunk_size)
                if not data:
                    break
                try:
                    conn.send(data)
                except OSError as e:
                    send_err = e
                    diag_exception("upload.http.send.error", e, upload_id=self._diag_id,
                                   file_index=self._diag_file_index, bytes_sent=sent, bytes_expected=file_size)
                    break
                sent += len(data)
                if file_size > 0:
                    pct = int(sent * 100 / file_size)
                    if pct != last_pct:
                        last_pct = pct
                        self.progress_signal.emit(pct)

        if send_err is not None:
            # Server may have returned an HTTP error (e.g. iPhone storage full) before closing the socket
            try:
                resp = conn.getresponse()
                raw = resp.read().decode("utf-8", "ignore")
                status = resp.status
                conn.close()
                try:
                    parsed = json.loads(raw)
                except Exception:
                    parsed = {"ok": False, "error": raw[:300] or str(send_err)}
                elapsed = max(time.perf_counter() - t0, 0.001)
                return status, parsed, (sent / elapsed)
            except Exception as exc:
                diag_exception("upload.http.error_response.error", exc, upload_id=self._diag_id,
                               file_index=self._diag_file_index, bytes_sent=sent)
                conn.close()
                raise send_err

        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "ignore")
        status = resp.status
        conn.close()
        elapsed = max(time.perf_counter() - t0, 0.001)
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"ok": False, "error": raw[:300]}
        return status, parsed, (file_size / elapsed)

    def run(self):
        started = time.perf_counter()
        diag("upload.batch.start", upload_id=self._diag_id, file_count=len(self.file_paths),
             host=self.host, port=self.port, via_usb=self.via_usb, target=self.target,
             auto_convert_video=self.auto_convert_video)
        try:
            self._run_upload()
        except Exception as exc:
            diag_exception("upload.batch.unhandled", exc, upload_id=self._diag_id, file_index=self._diag_file_index)
            raise
        finally:
            diag("upload.batch.end", upload_id=self._diag_id,
                 elapsed_ms=round((time.perf_counter() - started) * 1000, 1))

    def _run_upload(self):
        ok_count = 0
        fail_count = 0
        total_files = len(self.file_paths)
        mode_tag = "USB" if self.via_usb else "Wi-Fi"

        for idx, orig_path in enumerate(self.file_paths, start=1):
            self._diag_file_index = idx
            if not os.path.isfile(orig_path):
                diag("upload.file.missing", level="WARNING", upload_id=self._diag_id, file_index=idx)
                continue

            upload_path, is_temp = self._maybe_convert_video(orig_path)
            filename = Path(orig_path).stem + ".mp4" if is_temp else Path(upload_path).name
            file_size = os.path.getsize(upload_path)
            diag("upload.file.start", upload_id=self._diag_id, file_index=idx, bytes_expected=file_size,
                 extension=Path(upload_path).suffix.lower(), converted=is_temp)
            self.log_signal.emit(
                f"[{idx}/{total_files}] [{mode_tag}] Đang gửi {filename} ({format_bytes(file_size)})..."
            )
            self.progress_signal.emit(0)

            try:
                try:
                    status, data, bps = self._stream_upload(upload_path, filename)
                except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, http.client.RemoteDisconnected) as exc:
                    diag_exception("upload.file.retry", exc, upload_id=self._diag_id, file_index=idx, attempt=2)
                    self.log_signal.emit("  -> Kết nối USB bị ngắt giữa chừng, đang tự động thử gửi lại...")
                    self.progress_signal.emit(0)
                    time.sleep(0.6)
                    status, data, bps = self._stream_upload(upload_path, filename)
                speed_str = f"{bps / (1024 * 1024):.1f} MB/s"
                if status == 200 and data.get("ok"):
                    ok_count += 1
                    diag("upload.file.complete", upload_id=self._diag_id, file_index=idx, status=status,
                         bytes_sent=file_size, saved_to=data.get("savedTo"), converted=is_temp)
                    if data.get("savedTo") == "photos":
                        alb = data.get("album") or "Gần đây (Recents)"
                        self.log_signal.emit(
                            f"  -> XONG ({speed_str}): Đã lưu vào Ảnh ({data.get('mediaType', 'media')}) | Album: {alb}"
                        )
                    else:
                        self.log_signal.emit(f"  -> XONG ({speed_str}): Đã lưu vào Tệp ({data.get('path', '')})")
                else:
                    fail_count += 1
                    diag("upload.file.rejected", level="WARNING", upload_id=self._diag_id, file_index=idx,
                         status=status, response_ok=bool(data.get("ok")))
                    err_vi = translate_error_vi(data.get("error", "Unknown error"), status_code=status)
                    self.last_error_vi = err_vi
                    self.log_signal.emit(f"  -> LỖI ({status}): {err_vi}")
            except Exception as e:
                diag_exception("upload.file.error", e, upload_id=self._diag_id, file_index=idx)
                fail_count += 1
                err_vi = translate_error_vi(e)
                self.last_error_vi = err_vi
                self.log_signal.emit(f"  -> LỖI kết nối: {err_vi}")
            finally:
                if is_temp and os.path.exists(upload_path):
                    try:
                        os.remove(upload_path)
                    except OSError as exc:
                        diag_exception("upload.temp_cleanup.error", exc, upload_id=self._diag_id, file_index=idx)

        self.progress_signal.emit(100 if ok_count > 0 else 0)
        diag("upload.batch.complete", upload_id=self._diag_id, successful=ok_count, failed=fail_count,
             requested=total_files, skipped=total_files - ok_count - fail_count)
        self.done_signal.emit(ok_count, fail_count)


_IPHONE_MODEL_MAP = {
    "iPhone8,1": "6s", "iPhone8,2": "6s Plus", "iPhone8,4": "SE",
    "iPhone9,1": "7", "iPhone9,2": "7 Plus", "iPhone9,3": "7", "iPhone9,4": "7 Plus",
    "iPhone10,1": "8", "iPhone10,2": "8 Plus", "iPhone10,3": "X",
    "iPhone10,4": "8", "iPhone10,5": "8 Plus", "iPhone10,6": "X",
    "iPhone11,2": "XS", "iPhone11,4": "XS Max", "iPhone11,6": "XS Max", "iPhone11,8": "XR",
    "iPhone12,1": "11", "iPhone12,3": "11 Pro", "iPhone12,5": "11 Pro Max", "iPhone12,8": "SE 2",
    "iPhone13,1": "12 mini", "iPhone13,2": "12", "iPhone13,3": "12 Pro", "iPhone13,4": "12 Pro Max",
    "iPhone14,2": "13 Pro", "iPhone14,3": "13 Pro Max", "iPhone14,4": "13 mini", "iPhone14,5": "13",
    "iPhone14,6": "SE 3", "iPhone14,7": "14", "iPhone14,8": "14 Plus",
    "iPhone15,2": "14 Pro", "iPhone15,3": "14 Pro Max", "iPhone15,4": "15", "iPhone15,5": "15 Plus",
    "iPhone16,1": "15 Pro", "iPhone16,2": "15 Pro Max",
    "iPhone17,1": "16 Pro", "iPhone17,2": "16 Pro Max", "iPhone17,3": "16", "iPhone17,4": "16 Plus",
}


def usbmux_query_device_info(dev_id: int, timeout: float = 1.2) -> dict:
    """Query iPhone DeviceName, ProductType, ProductVersion over USB lockdownd (port 62078), zero external deps."""
    out = {"name": "", "model": "", "ios_version": ""}
    try:
        s = usbmux_connect_device(dev_id, 62078, timeout=timeout)
    except Exception as exc:
        diag_exception("usbmux.device_info.connect.error", exc, device_id=dev_id, remote_port=62078)
        return out
    try:
        s.settimeout(timeout)
        for key, out_key in (("DeviceName", "name"), ("ProductType", "model"), ("ProductVersion", "ios_version")):
            req = plistlib.dumps({"Request": "GetValue", "Key": key})
            s.sendall(struct.pack(">I", len(req)) + req)
            hdr = b""
            while len(hdr) < 4:
                c = s.recv(4 - len(hdr))
                if not c:
                    diag("usbmux.device_info.eof", level="WARNING", device_id=dev_id, phase="header")
                    return out
                hdr += c
            n = struct.unpack(">I", hdr)[0]
            if n <= 0 or n > 1_048_576:
                diag("usbmux.device_info.invalid_length", level="WARNING", device_id=dev_id, response_length=n)
                return out
            body = b""
            while len(body) < n:
                c = s.recv(n - len(body))
                if not c:
                    diag("usbmux.device_info.eof", level="WARNING", device_id=dev_id, phase="body",
                         bytes_received=len(body), bytes_expected=n)
                    return out
                body += c
            val = plistlib.loads(body).get("Value", "")
            if isinstance(val, str):
                out[out_key] = val.strip()
        if out["model"] in _IPHONE_MODEL_MAP:
            out["model"] = _IPHONE_MODEL_MAP[out["model"]]
    except Exception as exc:
        diag_exception("usbmux.device_info.error", exc, device_id=dev_id)
    finally:
        try:
            s.close()
        except OSError:
            pass
    return out


def wifi_query_device_info(ip: str, media_port: int, timeout: float = 0.8) -> dict:
    """Query iPhone deviceName, model, iosVersion from /api/ping over Wi-Fi (backwards-compatible)."""
    out = {"name": "", "model": "", "ios_version": ""}
    try:
        r = requests.get(f"http://{ip}:{media_port}/api/ping", timeout=timeout)
        diag("scan.wifi.device_info.response", level="DEBUG" if r.status_code == 200 else "WARNING",
             host=ip, port=media_port, endpoint="/api/ping", status=r.status_code)
        if r.status_code == 200:
            data = r.json()
            if isinstance(data, dict) and data.get("ok"):
                name = str(data.get("deviceName") or "").strip()
                raw_model = str(data.get("model") or "").strip()
                ios_ver = str(data.get("iosVersion") or "").strip()
                out["name"] = name
                out["model"] = _IPHONE_MODEL_MAP.get(raw_model, raw_model)
                out["ios_version"] = ios_ver
    except Exception as exc:
        diag_exception("scan.wifi.device_info.error", exc, host=ip, port=media_port, endpoint="/api/ping")
    return out


class ScanDevicesWorker(QThread):
    found_signal = Signal(list)
    log_signal = Signal(str)

    def __init__(self, vnc_port: int = 5901, media_port: int = 5910, mode: str = "usb"):
        super().__init__()
        self.vnc_port = vnc_port
        self.media_port = media_port
        self.mode = mode  # "usb", "wifi", or "all"
        self._diag_id = new_session_id("scan")

    def _get_local_prefix(self) -> str:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            local_ip = s.getsockname()[0]
        except Exception as exc:
            diag_exception("scan.local_prefix.fallback", exc, scan_id=self._diag_id)
            local_ip = "192.168.1.1"
        finally:
            s.close()
        return ".".join(local_ip.split(".")[:3])

    def run(self):
        started = time.perf_counter()
        diag("scan.start", scan_id=self._diag_id, mode=self.mode, vnc_port=self.vnc_port, media_port=self.media_port)
        try:
            self._run_scan()
        except Exception as exc:
            diag_exception("scan.unhandled", exc, scan_id=self._diag_id, mode=self.mode)
            raise
        finally:
            diag("scan.end", scan_id=self._diag_id, mode=self.mode,
                 elapsed_ms=round((time.perf_counter() - started) * 1000, 1))

    def _run_scan(self):
        devices = []

        # 1. USB devices via usbmuxd
        if self.mode in ("usb", "all"):
            usb_devs = usbmux_list_usb_devices()
            diag("scan.usb.enumerated", scan_id=self._diag_id, device_count=len(usb_devs))
            for u in usb_devs:
                dev_id = u["device_id"]
                udid = u["udid"]
                short_udid = udid[:13] + "..." if len(udid) > 16 else udid
                has_vnc = False
                has_media = False
                for port, flag in ((self.vnc_port, "vnc"), (self.media_port, "media")):
                    try:
                        s = usbmux_connect_device(dev_id, port, timeout=1.5)
                        s.close()
                        if flag == "vnc":
                            has_vnc = True
                        else:
                            has_media = True
                    except Exception as exc:
                        diag_exception("scan.usb.probe.error", exc, scan_id=self._diag_id, device_id=dev_id,
                                       device_tag=device_tag(udid), remote_port=port, service=flag)
                diag("scan.usb.device", scan_id=self._diag_id, device_id=dev_id, device_tag=device_tag(udid),
                     vnc_available=has_vnc, media_available=has_media)
                if has_vnc or has_media:
                    info = usbmux_query_device_info(dev_id)
                    dev_name = info.get("name", "")
                    model = info.get("model", "")
                    ios_ver = info.get("ios_version", "")
                    if dev_name:
                        if model and ios_ver:
                            label = f"{dev_name} · {model} ({ios_ver})"
                        elif ios_ver:
                            label = f"{dev_name} ({ios_ver})"
                        else:
                            label = dev_name
                    elif model and ios_ver:
                        label = f"iPhone {model} ({ios_ver})"
                    else:
                        label = short_udid
                    devices.append(
                        {
                            "key": f"usb:{udid}",
                            "mode": "usb",
                            "device_id": dev_id,
                            "udid": udid,
                            "name": dev_name,
                            "model": model,
                            "ios_version": ios_ver,
                            "ip": "127.0.0.1",
                            "vnc": has_vnc,
                            "media": has_media,
                            "label": label,
                        }
                    )

        # 2. Wi-Fi / LAN devices (2-pass: ARP-known IPs first with 1.1s timeout so sleeping iPhones never drop, then gentle /24 sweep)
        if self.mode in ("wifi", "all"):
            prefix = self._get_local_prefix()
            self.log_signal.emit(f"[Quét LAN] Đang tìm iPhone trong dải {prefix}.1-254...")

            def _arp_ips(pfx: str) -> list[str]:
                ips: list[str] = []
                try:
                    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    out = subprocess.check_output(
                        ["arp", "-a"], text=True, errors="replace", timeout=2.0, creationflags=creationflags
                    )
                    for m in re.finditer(rf"\b({re.escape(pfx)}\.(\d{{1,3}}))\b", out):
                        ip_s = m.group(1)
                        oct4 = int(m.group(2))
                        if 1 <= oct4 <= 254 and ip_s not in ips:
                            ips.append(ip_s)
                except Exception as exc:
                    diag_exception("scan.arp.error", exc, scan_id=self._diag_id)
                return ips

            def probe(args):
                ip, port, t_out = args
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.settimeout(t_out)
                try:
                    if sock.connect_ex((ip, port)) == 0:
                        return (ip, port)
                finally:
                    sock.close()
                return None

            arp_list = _arp_ips(prefix)
            diag("scan.wifi.start", scan_id=self._diag_id, prefix=prefix, arp_host_count=len(arp_list))
            arp_set = set(arp_list)
            by_ip: dict[str, dict] = {}

            # Pass 1: ARP-cached LAN hosts (small burst, 1.1s timeout -> wakes iOS Wi-Fi DTIM power-save reliably)
            if arp_list:
                p1_targets = [(ip, p, 1.1) for ip in arp_list for p in (self.vnc_port, self.media_port)]
                with concurrent.futures.ThreadPoolExecutor(max_workers=32) as ex:
                    for res in ex.map(probe, p1_targets):
                        if not res:
                            continue
                        ip, port = res
                        info = by_ip.setdefault(ip, {"ip": ip, "vnc": False, "media": False})
                        if port == self.vnc_port:
                            info["vnc"] = True
                        if port == self.media_port:
                            info["media"] = True

            # Pass 2: Remaining /24 hosts not in ARP (gentle 48-worker sweep to avoid router SYN-flood drop)
            p2_targets = [
                (f"{prefix}.{i}", p, 0.55)
                for i in range(1, 255)
                if f"{prefix}.{i}" not in arp_set
                for p in (self.vnc_port, self.media_port)
            ]
            with concurrent.futures.ThreadPoolExecutor(max_workers=48) as ex:
                for res in ex.map(probe, p2_targets):
                    if not res:
                        continue
                    ip, port = res
                    info = by_ip.setdefault(ip, {"ip": ip, "vnc": False, "media": False})
                    if port == self.vnc_port:
                        info["vnc"] = True
                    if port == self.media_port:
                        info["media"] = True

            for ip in sorted(by_ip.keys(), key=lambda x: [int(p) for p in x.split(".")]):
                info = by_ip[ip]
                dev_name = ""
                model = ""
                ios_ver = ""
                if info["media"]:
                    winfo = wifi_query_device_info(ip, self.media_port)
                    dev_name = winfo.get("name", "")
                    model = winfo.get("model", "")
                    ios_ver = winfo.get("ios_version", "")
                last_oct = ip.split(".")[-1]
                if dev_name:
                    if model and ios_ver:
                        label = f"{dev_name} · {model} ({ios_ver}) · .{last_oct}"
                    elif ios_ver:
                        label = f"{dev_name} ({ios_ver}) · .{last_oct}"
                    else:
                        label = f"{dev_name} · {ip}"
                elif model and ios_ver:
                    label = f"iPhone {model} ({ios_ver}) · .{last_oct}"
                else:
                    label = ip if info["media"] else f"{ip} (VNC)"
                devices.append(
                    {
                        "key": f"wifi:{ip}",
                        "mode": "wifi",
                        "device_id": None,
                        "udid": None,
                        "name": dev_name,
                        "model": model,
                        "ios_version": ios_ver,
                        "ip": ip,
                        "vnc": info["vnc"],
                        "media": info["media"],
                        "label": label,
                    }
                )

        diag("scan.complete", scan_id=self._diag_id, mode=self.mode, device_count=len(devices),
             usb_count=sum(d.get("mode") == "usb" for d in devices),
             wifi_count=sum(d.get("mode") == "wifi" for d in devices))
        self.found_signal.emit(devices)


class DownloadWorker(QThread):
    log_signal = Signal(str)
    progress_signal = Signal(int)
    done_signal = Signal(bool, str)

    def __init__(self, url: str, dest_path: str):
        super().__init__()
        self.url = url
        self.dest_path = dest_path
        self._diag_id = new_session_id("download")

    def run(self):
        started = time.perf_counter()
        got = 0
        total = 0
        fields = {"download_id": self._diag_id}
        try:
            parsed_url = urllib.parse.urlsplit(self.url)
            fields.update(host=parsed_url.hostname, port=parsed_url.port)
        except (TypeError, ValueError):
            pass  # Diagnostics must not change how requests reports an invalid URL.
        diag("download.start", **fields)
        try:
            self.log_signal.emit(f"Đang tải về: {self.dest_path}...")
            t0 = time.perf_counter()
            with requests.get(self.url, stream=True, timeout=(10, 600)) as r:
                diag("download.http.response", level="INFO" if r.status_code < 400 else "WARNING",
                     status=r.status_code, **fields)
                r.raise_for_status()
                total = int(r.headers.get("Content-Length", "0"))
                got = 0
                with open(self.dest_path, "wb") as f:
                    for chunk in r.iter_content(chunk_size=262144):
                        if chunk:
                            f.write(chunk)
                            got += len(chunk)
                            if total > 0:
                                self.progress_signal.emit(int(got * 100 / total))
            elapsed = max(time.perf_counter() - t0, 0.001)
            speed = got / elapsed / (1024 * 1024)
            diag("download.complete", bytes_received=got, bytes_expected=total, bytes_per_s=round(got / elapsed),
                 elapsed_ms=round((time.perf_counter() - started) * 1000, 1), **fields)
            self.progress_signal.emit(100)
            self.done_signal.emit(True, f"{self.dest_path} ({speed:.1f} MB/s)")
        except Exception as e:
            diag_exception("download.error", e, bytes_received=got, bytes_expected=total,
                           elapsed_ms=round((time.perf_counter() - started) * 1000, 1), **fields)
            self.done_signal.emit(False, translate_error_vi(e))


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
            "(Ưu tiên truyền thẳng qua Cáp USB siêu tốc — Ảnh & Video tự vào Album Ảnh iPhone)"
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
        self.setWindowTitle("fakeRemote — Điều khiển iPhone & Truyền Ảnh/Video/File (USB + Wi-Fi)")
        self.resize(1280, 780)
        self.setAcceptDrops(True)
        self.worker: QThread | None = None
        self.scan_worker: ScanDevicesWorker | None = None
        self.usb_forwarders: dict[str, USBPortForwarder] = {}
        self.active_usb_device_id: int | None = None

        self._apply_dark_theme()
        self._build_ui()
        self.scan_devices()

    def closeEvent(self, event):
        self._clear_usb_forwarders()
        super().closeEvent(event)

    def _clear_usb_forwarders(self):
        for fw in self.usb_forwarders.values():
            fw.close()
        self.usb_forwarders.clear()
        self.active_usb_device_id = None

    def _ensure_usb_forwarders(self, device_id: int):
        if self.active_usb_device_id == device_id and "media" in self.usb_forwarders:
            return
        self._clear_usb_forwarders()
        vnc_p = int(self.vnc_port_edit.text().strip() or "5901")
        media_p = int(self.media_port_edit.text().strip() or "5910")
        http_p = int(self.http_port_edit.text().strip() or "5801")
        self.usb_forwarders["vnc"] = USBPortForwarder(device_id, vnc_p)
        self.usb_forwarders["media"] = USBPortForwarder(device_id, media_p)
        self.usb_forwarders["http"] = USBPortForwarder(device_id, http_p)
        self.active_usb_device_id = device_id
        self.log(
            f"[USB Tunnel] Đã mở cầu nối cáp USB trực tiếp: "
            f"VNC->127.0.0.1:{self.usb_forwarders['vnc'].local_port}, "
            f"Media->127.0.0.1:{self.usb_forwarders['media'].local_port}"
        )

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
        bar.addWidget(QLabel("iPhone:"))
        self.ip_combo = QComboBox()
        self.ip_combo.setEditable(True)
        self.ip_combo.setMinimumWidth(300)
        self.ip_combo.setPlaceholderText("Đang quét USB & Wi-Fi...")
        self.ip_combo.activated.connect(self._on_device_selected)
        bar.addWidget(self.ip_combo)

        self.scan_btn = QPushButton("Quét USB / LAN")
        self.scan_btn.clicked.connect(self.scan_devices)
        bar.addWidget(self.scan_btn)

        bar.addWidget(QLabel("VNC:"))
        self.vnc_port_edit = QLineEdit("5901")
        self.vnc_port_edit.setFixedWidth(52)
        bar.addWidget(self.vnc_port_edit)

        bar.addWidget(QLabel("Media:"))
        self.media_port_edit = QLineEdit("5910")
        self.media_port_edit.setFixedWidth(52)
        bar.addWidget(self.media_port_edit)

        bar.addWidget(QLabel("noVNC:"))
        self.http_port_edit = QLineEdit("5801")
        self.http_port_edit.setFixedWidth(52)
        bar.addWidget(self.http_port_edit)

        self.ping_btn = QPushButton("Kết nối")
        self.ping_btn.setObjectName("PrimaryBtn")
        self.ping_btn.clicked.connect(self.connect_and_refresh)
        bar.addWidget(self.ping_btn)

        self.tightvnc_btn = QPushButton("Mở TightVNC")
        self.tightvnc_btn.setObjectName("AccentBtn")
        self.tightvnc_btn.clicked.connect(self.open_tightvnc)
        bar.addWidget(self.tightvnc_btn)

        self.novnc_btn = QPushButton("Nhúng noVNC")
        self.novnc_btn.clicked.connect(self.load_novnc)
        bar.addWidget(self.novnc_btn)

        bar.addStretch()
        self.status_lbl = QLabel("Đang quét...")
        self.status_lbl.setStyleSheet("color: #f0883e; font-weight: 600;")
        bar.addWidget(self.status_lbl)
        root.addLayout(bar)

        # --- Main Splitter ---
        splitter = QSplitter(Qt.Horizontal)

        left_panel = QWidget()
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 0, 0)

        self.webview = QWebEngineView()
        self.webview.setHtml(
            """
            <html><body style="background:#0d1117;color:#8b949e;font-family:'Segoe UI',sans-serif;
            display:flex;align-items:center;justify-content:center;height:95vh;margin:0;text-align:center;">
            <div>
                <h2 style="color:#e6edf3;margin-bottom:8px;">fakeRemote — USB & Wi-Fi</h2>
                <p>1. Chọn thiết bị <b>[USB]</b> ở góc trên để điều khiển & truyền ảnh/video siêu tốc qua cáp USB.<br/>
                2. Bấm <b>Mở TightVNC</b> để điều khiển siêu mượt, hoặc bật HTTP port để dùng <b>Nhúng noVNC</b>.</p>
                <p style="color:#3fb950;">Kéo thả Ảnh / Video / File vào bất kỳ đâu để đẩy thẳng vào Album Ảnh iPhone!</p>
            </div></body></html>
            """
        )
        left_layout.addWidget(self.webview, 1)
        splitter.addWidget(left_panel)

        right_panel = QWidget()
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(6, 0, 0, 0)
        right_layout.setSpacing(8)

        self.drop_zone = DropZone()
        self.drop_zone.files_dropped.connect(self.start_upload)
        right_layout.addWidget(self.drop_zone)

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
        self.album_combo.addItem("")
        self.album_combo.addItem("PC Transfers")
        self.album_combo.setCurrentText("PC Transfers")
        opt_row2.addWidget(self.album_combo, 1)

        self.ffmpeg_chk = QCheckBox("Tự convert video bằng FFmpeg")
        self.ffmpeg_chk.setChecked(find_ffmpeg() is not None)
        opt_row2.addWidget(self.ffmpeg_chk)
        right_layout.addLayout(opt_row2)

        btn_row = QHBoxLayout()
        pick_media_btn = QPushButton("Chọn Ảnh / Video gửi lên iPhone")
        pick_media_btn.setObjectName("PrimaryBtn")
        pick_media_btn.clicked.connect(self.pick_media)
        btn_row.addWidget(pick_media_btn)

        pick_file_btn = QPushButton("Chọn File bất kỳ")
        pick_file_btn.clicked.connect(self.pick_files)
        btn_row.addWidget(pick_file_btn)
        right_layout.addLayout(btn_row)

        self.progress = QProgressBar()
        self.progress.setValue(0)
        right_layout.addWidget(self.progress)

        self.tabs = QTabWidget()

        photos_tab = QWidget()
        p_layout = QVBoxLayout(photos_tab)
        p_btns = QHBoxLayout()
        refresh_p_btn = QPushButton("Tải lại Ảnh/Video")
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

        files_tab = QWidget()
        f_layout = QVBoxLayout(files_tab)
        f_btns = QHBoxLayout()
        refresh_f_btn = QPushButton("Tải lại Tệp")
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

        self.log_box = QTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setFont(QFont("Consolas", 10))
        self.tabs.addTab(self.log_box, "Nhật ký")

        right_layout.addWidget(self.tabs, 1)
        splitter.addWidget(right_panel)
        splitter.setSizes([580, 680])
        root.addWidget(splitter, 1)

    def current_device(self) -> dict | None:
        idx = self.ip_combo.currentIndex()
        if idx >= 0:
            data = self.ip_combo.itemData(idx)
            if isinstance(data, dict) and self.ip_combo.currentText() == data.get("label"):
                return data
        text = self.ip_combo.currentText().strip()
        if not text:
            return None
        ip = text.split()[0]
        return {"mode": "wifi", "device_id": None, "ip": ip}

    def resolve_endpoint(self, kind: str) -> tuple[str, int, bool]:
        """Returns (host, port, is_usb)."""
        dev = self.current_device()
        if not dev:
            return ("", 0, False)
        if dev["mode"] == "usb" and dev.get("device_id") is not None:
            self._ensure_usb_forwarders(dev["device_id"])
            return ("127.0.0.1", self.usb_forwarders[kind].local_port, True)
        port_map = {
            "vnc": int(self.vnc_port_edit.text().strip() or "5901"),
            "media": int(self.media_port_edit.text().strip() or "5910"),
            "http": int(self.http_port_edit.text().strip() or "5801"),
        }
        return (dev["ip"], port_map[kind], False)

    def media_base_url(self) -> str:
        host, port, _ = self.resolve_endpoint("media")
        return f"http://{host}:{port}"

    def scan_devices(self):
        if self.scan_worker and self.scan_worker.isRunning():
            return
        self.scan_btn.setEnabled(False)
        self.scan_btn.setText("Đang quét...")
        vnc_p = int(self.vnc_port_edit.text().strip() or "5901")
        media_p = int(self.media_port_edit.text().strip() or "5910")
        self.scan_worker = ScanDevicesWorker(vnc_p, media_p)
        self.scan_worker.log_signal.connect(self.log)
        self.scan_worker.found_signal.connect(self._on_scan_done)
        self.scan_worker.start()

    def _on_scan_done(self, devices: list):
        self.scan_btn.setEnabled(True)
        self.scan_btn.setText("Quét USB / LAN")
        self.ip_combo.clear()
        if not devices:
            self.status_lbl.setText("Không thấy thiết bị")
            self.log("[Quét] Không tìm thấy iPhone nào qua USB hoặc LAN.")
            return
        best_idx = 0
        for i, d in enumerate(devices):
            self.ip_combo.addItem(d["label"], d)
            self.log(f"[Quét] Tìm thấy: {d['label']}")
        # Prefer USB with media, then Wi-Fi with media
        for i, d in enumerate(devices):
            if d["mode"] == "usb" and d["media"]:
                best_idx = i
                break
            if d["media"] and not (devices[best_idx]["mode"] == "usb" and devices[best_idx]["media"]):
                best_idx = i
        self.ip_combo.setCurrentIndex(best_idx)
        if devices[best_idx]["media"]:
            self.connect_and_refresh()

    def _on_device_selected(self, idx: int):
        self.connect_and_refresh()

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
        host, port, is_usb = self.resolve_endpoint("vnc")
        if not host:
            QMessageBox.warning(self, "Chưa chọn iPhone", "Vui lòng chọn hoặc nhập IP iPhone.")
            return
        subprocess.Popen([exe, f"{host}::{port}"])
        self.log(f"[VNC] Đã mở TightVNC Viewer ({'USB' if is_usb else 'Wi-Fi'}) -> {host}::{port}")

    def load_novnc(self):
        host, port, _ = self.resolve_endpoint("http")
        if not host:
            return
        url = f"http://{host}:{port}/vnc.html?autoconnect=1&resize=scale"
        self.webview.load(QUrl(url))
        self.log(f"[noVNC] Đang tải {url}")

    def connect_and_refresh(self):
        host, port, is_usb = self.resolve_endpoint("media")
        if not host:
            return
        url = f"http://{host}:{port}/api/ping"
        try:
            r = requests.get(url, timeout=4)
            data = r.json()
            if data.get("ok"):
                tag = "Cáp USB" if is_usb else host
                self.status_lbl.setText(f"Đã kết nối ({tag})")
                self.status_lbl.setStyleSheet("color: #3fb950; font-weight: 600;")
                self.log(
                    f"[PING] OK ({tag}) | VNC:{data.get('vncPort')} | Media:{data.get('mediaPort')} | "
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
        host, port, is_usb = self.resolve_endpoint("media")
        if not host:
            QMessageBox.warning(self, "Chưa chọn iPhone", "Vui lòng chọn thiết bị trước khi gửi.")
            return
        self.tabs.setCurrentWidget(self.log_box)
        self.worker = UploadWorker(
            host=host,
            port=port,
            file_paths=paths,
            target=self.target_combo.currentData(),
            album=self.album_combo.currentText(),
            auto_convert_video=self.ffmpeg_chk.isChecked(),
            via_usb=is_usb,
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
