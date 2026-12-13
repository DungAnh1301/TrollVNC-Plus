import time
import zlib
import queue
import struct
import socket
import threading

from PySide6.QtCore import Qt, QRect, QPoint, QTimer, Signal
from PySide6.QtGui import QImage, QPainter, QColor, qRgb
from PySide6.QtWidgets import QWidget

from h264_stream_client import H264StreamClient

# RFB Encodings
ENC_RAW = 0
ENC_COPYRECT = 1
ENC_TIGHT = 7
ENC_COMPRESS_LEVEL_1 = -255  # -256 + 1 (fastest zlib for USB)
ENC_COMPRESS_LEVEL_4 = -252  # -256 + 4 (balanced for Wi-Fi)
ENC_JPEG_QUALITY_8 = -24     # -32 + 8 (sharp JPEG for USB)
ENC_JPEG_QUALITY_6 = -26     # -32 + 6 (lighter JPEG for Wi-Fi)
ENC_DESKTOP_SIZE = -223

# Qt Key -> X11 Keysym mapping (full PC keyboard -> iOS HID via TrollVNC)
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


_SHIFTED_ASCII = frozenset('ABCDEFGHIJKLMNOPQRSTUVWXYZ!@#$%^&*()_+{}|:"<>?~')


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


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray(n)
    view = memoryview(buf)
    got = 0
    while got < n:
        r = sock.recv_into(view[got:])
        if r <= 0:
            raise ConnectionError("RFB socket closed")
        got += r
    return bytes(buf)


def _read_compact_len(sock: socket.socket) -> int:
    b0 = _recv_exact(sock, 1)[0]
    length = b0 & 0x7F
    if b0 & 0x80:
        b1 = _recv_exact(sock, 1)[0]
        length |= (b1 & 0x7F) << 7
        if b1 & 0x80:
            b2 = _recv_exact(sock, 1)[0]
            length |= b2 << 14
    return length


def _decode_tight_gradient(data: bytes, w: int, h: int) -> bytes:
    out = bytearray(w * h * 3)
    prev_row = bytearray(w * 3)
    idx = 0
    for y in range(h):
        cur_row = bytearray(w * 3)
        for x in range(w):
            base = x * 3
            for c in range(3):
                left = cur_row[base - 3 + c] if x > 0 else 0
                top = prev_row[base + c] if y > 0 else 0
                tl = prev_row[base - 3 + c] if (x > 0 and y > 0) else 0
                est = left + top - tl
                if est < 0:
                    est = 0
                elif est > 255:
                    est = 255
                val = (est + data[idx]) & 0xFF
                cur_row[base + c] = val
                out[idx] = val
                idx += 1
        prev_row = cur_row
    return bytes(out)


class NativeRFBClient:
    """Single-socket RFB 3.8 client with native Tight (JPEG + zlib + Fill + Palette) + CopyRect + Raw decoding."""

    def __init__(self, on_frame_cb, on_resize_cb, on_connected_cb, on_disconnected_cb):
        self._on_frame = on_frame_cb
        self._on_resize = on_resize_cb
        self._on_connected = on_connected_cb
        self._on_disconnected = on_disconnected_cb

        self._stop = threading.Event()
        self._send_q: queue.Queue = queue.Queue()
        self._fb_lock = threading.Lock()
        self._fb: QImage | None = None
        self._fb_w = 0
        self._fb_h = 0
        self._sock: socket.socket | None = None
        self._rx_thread: threading.Thread | None = None
        self._tx_thread: threading.Thread | None = None
        self._held_keys: set[int] = set()
        self._zstreams = [zlib.decompressobj() for _ in range(4)]
        self._stat_frames = 0

    def consume_stats(self) -> tuple[int, int, float]:
        f = self._stat_frames
        self._stat_frames = 0
        return f, 0, 0.0

    def set_max_fps(self, _max_fps: int):
        pass

    @property
    def connected(self) -> bool:
        return self._sock is not None and not self._stop.is_set()

    @property
    def fb_size(self) -> tuple[int, int]:
        return self._fb_w, self._fb_h

    def snapshot_image(self) -> QImage | None:
        with self._fb_lock:
            return self._fb.copy() if self._fb is not None else None

    def draw_into(self, painter: QPainter, target_rect: QRect) -> bool:
        """Zero-copy render of current framebuffer directly into QPainter (avoids 4MB copy every frame)."""
        with self._fb_lock:
            if self._fb is None or self._fb.isNull():
                return False
            painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
            painter.drawImage(target_rect, self._fb)
            return True

    def start(self, host: str, port: int, is_usb: bool = True):
        self.stop()
        self._stop.clear()
        self._send_q = queue.Queue()
        self._held_keys.clear()
        self._rx_thread = threading.Thread(
            target=self._run, args=(host, port, is_usb), daemon=True
        )
        self._rx_thread.start()

    def stop(self):
        self._stop.set()
        self._send_q.put(None)
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def send_pointer(self, button_mask: int, x: int, y: int):
        if self._stop.is_set() or self._fb_w <= 0 or self._fb_h <= 0:
            return
        x = max(0, min(x, self._fb_w - 1))
        y = max(0, min(y, self._fb_h - 1))
        self._send_q.put(struct.pack(">BBHH", 5, button_mask & 0xFF, x, y))

    def send_key(self, keysym: int, down: bool):
        if self._stop.is_set():
            return
        if down:
            self._held_keys.add(keysym)
        else:
            self._held_keys.discard(keysym)
        self._send_q.put(struct.pack(">BBHI", 4, 1 if down else 0, 0, keysym & 0xFFFFFFFF))

    def release_modifiers(self):
        if self._stop.is_set():
            return
        for ks in list(self._held_keys):
            self._send_q.put(struct.pack(">BBHI", 4, 0, 0, ks & 0xFFFFFFFF))
        self._held_keys.clear()
        for ks in (0xFFE3, 0xFFE4, 0xFFE9, 0xFFEA, 0xFFE1, 0xFFE2, 0xFFE7, 0xFFE8, 0xFFEB, 0xFFEC):
            self._send_q.put(struct.pack(">BBHI", 4, 0, 0, ks))

    def request_full_refresh(self):
        if not self._stop.is_set() and self._fb_w > 0 and self._fb_h > 0:
            self._send_q.put(struct.pack(">BBHHHH", 3, 0, 0, 0, self._fb_w, self._fb_h))

    def _tx_loop(self, sock: socket.socket):
        try:
            while not self._stop.is_set():
                pkt = self._send_q.get()
                if pkt is None:
                    break
                # Coalesce consecutive pointer moves without dropping button changes
                batch = bytearray(pkt)
                while not self._send_q.empty():
                    nxt = self._send_q.get_nowait()
                    if nxt is None:
                        return
                    batch.extend(nxt)
                sock.sendall(batch)
        except OSError:
            pass

    def _init_fb(self, w: int, h: int):
        with self._fb_lock:
            self._fb_w = w
            self._fb_h = h
            self._fb = QImage(w, h, QImage.Format_RGB32)
            self._fb.fill(Qt.black)
        self._on_resize(w, h)

    def _run(self, host: str, port: int, is_usb: bool):
        reason = "disconnected"
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.settimeout(4.0)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 512 * 1024)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 * 1024)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                if hasattr(socket, "SIO_KEEPALIVE_VALS"):
                    sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 15000, 3000))
            except OSError:
                pass
            sock.connect((host, port))
            self._sock = sock

            # 1. RFB handshake
            ver = _recv_exact(sock, 12)
            if not ver.startswith(b"RFB "):
                raise ConnectionError("Invalid RFB header")
            sock.sendall(b"RFB 003.008\n")

            nsec = _recv_exact(sock, 1)[0]
            if nsec == 0:
                raise ConnectionError("Server rejected connection")
            sec_types = _recv_exact(sock, nsec)
            if 1 not in sec_types:
                raise ConnectionError(f"Unsupported RFB security types: {list(sec_types)}")
            sock.sendall(b"\x01")
            auth_res = struct.unpack(">I", _recv_exact(sock, 4))[0]
            if auth_res != 0:
                raise ConnectionError("RFB authentication failed")

            # 2. ClientInit (shared=1) & ServerInit
            sock.sendall(b"\x01")
            init = _recv_exact(sock, 24)
            fb_w, fb_h = struct.unpack(">HH", init[0:4])
            name_len = struct.unpack(">I", init[20:24])[0]
            if name_len > 0:
                _recv_exact(sock, name_len)

            self._zstreams = [zlib.decompressobj() for _ in range(4)]
            self._init_fb(fb_w, fb_h)

            # 3. SetPixelFormat: 32bpp RGB32 (BGRA little-endian -> matches QImage.Format_RGB32 natively!)
            pf = struct.pack(
                ">BBBBBBBBHHHBBBxxx",
                0, 0, 0, 0,
                32, 24, 0, 1,
                255, 255, 255,
                16, 8, 0,
            )
            sock.sendall(pf)

            # 4. SetEncodings: Tight + CopyRect + Raw + DesktopSize + JPEG quality + Compression level
            encs = [
                ENC_TIGHT,
                ENC_COPYRECT,
                ENC_RAW,
                ENC_DESKTOP_SIZE,
                ENC_JPEG_QUALITY_8 if is_usb else ENC_JPEG_QUALITY_6,
                ENC_COMPRESS_LEVEL_1 if is_usb else ENC_COMPRESS_LEVEL_4,
            ]
            enc_pkt = struct.pack(">BBH", 2, 0, len(encs)) + b"".join(struct.pack(">i", e) for e in encs)
            sock.sendall(enc_pkt)

            sock.settimeout(None)
            self._tx_thread = threading.Thread(target=self._tx_loop, args=(sock,), daemon=True)
            self._tx_thread.start()

            self._on_connected(fb_w, fb_h)

            # Request initial full framebuffer
            self._send_q.put(struct.pack(">BBHHHH", 3, 0, 0, 0, self._fb_w, self._fb_h))

            # 5. Main RFB Server -> Client message loop
            while not self._stop.is_set():
                mtype = _recv_exact(sock, 1)[0]
                if mtype == 0:  # FramebufferUpdate
                    _recv_exact(sock, 1)  # padding
                    nrects = struct.unpack(">H", _recv_exact(sock, 2))[0]
                    for _ in range(nrects):
                        rx, ry, rw, rh, enc = struct.unpack(">HHHHi", _recv_exact(sock, 12))
                        if enc == ENC_DESKTOP_SIZE:
                            if rw > 0 and rh > 0:
                                self._init_fb(rw, rh)
                        elif enc == ENC_RAW:
                            raw = _recv_exact(sock, rw * rh * 4)
                            patch = QImage(raw, rw, rh, rw * 4, QImage.Format_RGB32)
                            with self._fb_lock:
                                if self._fb is not None:
                                    p = QPainter(self._fb)
                                    p.drawImage(rx, ry, patch)
                                    p.end()
                        elif enc == ENC_COPYRECT:
                            sx, sy = struct.unpack(">HH", _recv_exact(sock, 4))
                            with self._fb_lock:
                                if self._fb is not None:
                                    sub = self._fb.copy(sx, sy, rw, rh)
                                    p = QPainter(self._fb)
                                    p.drawImage(rx, ry, sub)
                                    p.end()
                        elif enc == ENC_TIGHT:
                            self._decode_tight_rect(sock, rx, ry, rw, rh)
                        else:
                            raise ConnectionError(f"Unsupported RFB encoding: {enc}")

                    # Pipeline next incremental update BEFORE notifying UI so iPhone encodes next frame in parallel
                    self._send_q.put(struct.pack(">BBHHHH", 3, 1, 0, 0, self._fb_w, self._fb_h))
                    self._stat_frames += 1
                    self._on_frame()

                elif mtype == 1:  # SetColorMapEntries
                    _recv_exact(sock, 3)
                    ncolors = struct.unpack(">H", _recv_exact(sock, 2))[0]
                    _recv_exact(sock, ncolors * 6)
                elif mtype == 2:  # Bell
                    pass
                elif mtype == 3:  # ServerCutText (ignored — handled by UTF-8 USB Media API)
                    _recv_exact(sock, 3)
                    tlen = struct.unpack(">I", _recv_exact(sock, 4))[0]
                    if tlen > 0:
                        _recv_exact(sock, tlen)
                else:
                    raise ConnectionError(f"Unknown RFB server message: {mtype}")
        except Exception as e:
            reason = str(e)
        finally:
            self._stop.set()
            self._send_q.put(None)
            self._sock = None
            try:
                sock.close()
            except OSError:
                pass
            self._on_disconnected(reason)

    def _decode_tight_rect(self, sock: socket.socket, rx: int, ry: int, rw: int, rh: int):
        cc = _recv_exact(sock, 1)[0]
        for i in range(4):
            if cc & (1 << i):
                self._zstreams[i] = zlib.decompressobj()

        sub = (cc >> 4) & 0x0F
        if sub == 0x08:  # FillCompression (3-byte TPIXEL RGB)
            rgb = _recv_exact(sock, 3)
            col = QColor(rgb[0], rgb[1], rgb[2])
            with self._fb_lock:
                if self._fb is not None:
                    p = QPainter(self._fb)
                    p.fillRect(rx, ry, rw, rh, col)
                    p.end()
            return

        if sub == 0x09:  # JpegCompression
            jlen = _read_compact_len(sock)
            jdata = _recv_exact(sock, jlen)
            img = QImage.fromData(jdata, "JPG")
            if not img.isNull():
                with self._fb_lock:
                    if self._fb is not None:
                        p = QPainter(self._fb)
                        p.drawImage(rx, ry, img)
                        p.end()
            return

        if sub & 0x08:
            raise ConnectionError(f"Unknown Tight subencoding: {sub}")

        # BasicCompression
        stream_id = (cc >> 4) & 0x03
        read_filter = bool(cc & 0x40)
        filter_id = _recv_exact(sock, 1)[0] if read_filter else 0

        palette = None
        num_colors = 0
        if filter_id == 1:  # PaletteFilter
            num_colors = _recv_exact(sock, 1)[0] + 1
            pal_bytes = _recv_exact(sock, num_colors * 3)
            palette = [
                qRgb(pal_bytes[i * 3], pal_bytes[i * 3 + 1], pal_bytes[i * 3 + 2])
                for i in range(num_colors)
            ]
            uncomp_len = ((rw + 7) // 8) * rh if num_colors <= 2 else rw * rh
        elif filter_id in (0, 2):  # CopyFilter or GradientFilter
            uncomp_len = rw * rh * 3
        else:
            raise ConnectionError(f"Unknown Tight filter: {filter_id}")

        if uncomp_len < 12:
            raw = _recv_exact(sock, uncomp_len)
        else:
            clen = _read_compact_len(sock)
            cdata = _recv_exact(sock, clen)
            raw = self._zstreams[stream_id].decompress(cdata)

        if filter_id == 1 and palette is not None:
            if num_colors <= 2:
                bpl = (rw + 7) // 8
                patch = QImage(raw, rw, rh, bpl, QImage.Format_Mono)
                patch.setColorTable(palette)
            else:
                patch = QImage(raw, rw, rh, rw, QImage.Format_Indexed8)
                patch.setColorTable(palette)
        elif filter_id == 2:
            rgb = _decode_tight_gradient(raw, rw, rh)
            patch = QImage(rgb, rw, rh, rw * 3, QImage.Format_RGB888)
        else:
            patch = QImage(raw, rw, rh, rw * 3, QImage.Format_RGB888)

        with self._fb_lock:
            if self._fb is not None:
                p = QPainter(self._fb)
                p.drawImage(rx, ry, patch)
                p.end()


class NativeVNCViewport(QWidget):
    """Pure Qt6 VNC viewport: zero child processes, zero minimize black-screen bugs, native drag-drop & keyboard."""

    fb_resized = Signal(int, int)
    connected_signal = Signal(int, int)
    disconnected_signal = Signal(str)
    files_dropped = Signal(list)

    _frame_ready = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        paste_media_handler=None,
        direct_type_paste_handler=None,
        pre_paste_text_handler=None,
        interact_sync_handler=None,
    ):
        super().__init__(parent)
        self._paste_media_handler = paste_media_handler
        self._direct_type_paste_handler = direct_type_paste_handler
        self._pre_paste_text_handler = pre_paste_text_handler
        self._interact_sync_handler = interact_sync_handler
        self._swallow_v_release = False
        self._is_direct_typing = False
        self._typing_lock = threading.Lock()
        self._wheel_accum = 0
        self._wheel_anchor = (0, 0)
        self._wheel_swiping = False
        self._wheel_sensitivity = 1.0
        self._wheel_timer = QTimer(self)
        self._wheel_timer.setSingleShot(True)
        self._wheel_timer.timeout.connect(self._flush_wheel_scroll)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.setAcceptDrops(True)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)

        self._vnc_client = NativeRFBClient(
            on_frame_cb=self._on_vnc_frame,
            on_resize_cb=self._on_vnc_resize,
            on_connected_cb=self._on_vnc_conn,
            on_disconnected_cb=self._on_vnc_disc,
        )
        self._h264_client = (
            H264StreamClient(
                on_frame_cb=self._on_h264_frame,
                on_resize_cb=self._on_h264_resize,
                on_connected_cb=self._on_h264_conn,
                on_disconnected_cb=self._on_h264_disc,
            )
            if H264StreamClient.is_available()
            else None
        )
        self._is_h264_active = False
        self._client = self._vnc_client
        self._frame_ready.connect(self._on_frame_ready)
        self._button_mask = 0
        self._dragging_files = False
        self._placeholder_text = "Đang kết nối fakeRemote...\n\nGõ full bàn phím & kéo thả Ảnh / Video thẳng vào đây!"
        self._has_frame = False
        self._paint_pending = False
        self._h264_fallback_params: tuple[str, int, bool] | None = None
        self._h264_falling_back = False
        self._h264_cooldown_until = 0.0
        self._h264_watchdog = QTimer(self)
        self._h264_watchdog.setSingleShot(True)
        self._h264_watchdog.timeout.connect(self._on_h264_watchdog_timeout)

    def _on_vnc_frame(self):
        if not self._is_h264_active:
            self._frame_ready.emit()

    def _on_vnc_resize(self, w: int, h: int):
        if not self._is_h264_active:
            self.fb_resized.emit(w, h)

    def _on_vnc_conn(self, w: int, h: int):
        if not self._is_h264_active:
            self.connected_signal.emit(w, h)

    def _on_vnc_disc(self, reason: str):
        if not self._is_h264_active:
            self.disconnected_signal.emit(reason)

    def _on_h264_frame(self):
        if self._is_h264_active:
            self._frame_ready.emit()

    def _on_h264_resize(self, w: int, h: int):
        if self._is_h264_active:
            self.fb_resized.emit(w, h)

    def _on_h264_conn(self, w: int, h: int):
        if self._is_h264_active:
            self.connected_signal.emit(w, h)

    def _on_h264_disc(self, reason: str):
        if self._is_h264_active:
            self.disconnected_signal.emit(reason)

    def is_h264_mode(self) -> bool:
        return self._is_h264_active

    def connect_to(
        self,
        host: str,
        port: int,
        is_usb: bool = True,
        use_h264: bool = False,
        usb_device_id: int | None = None,
        usb_udid: str | None = None,
        input_port: int = 5911,
        stream_port: int = 5912,
        bitrate_kbps: int = 12000,
        **_kwargs,
    ):
        self._has_frame = False
        self._button_mask = 0
        self._h264_falling_back = False
        self._h264_watchdog.stop()
        self._h264_fallback_params = (host, port, is_usb)
        self._placeholder_text = "Đang kết nối màn hình iPhone..."
        self.update()
        # If H.264 recently stalled with 0 frames, skip straight to VNC during cooldown
        if use_h264 and time.monotonic() < self._h264_cooldown_until:
            use_h264 = False
        if use_h264 and self._h264_client is not None:
            self._is_h264_active = True
            self._vnc_client.stop()
            self._client = self._h264_client
            self._h264_client.start(
                host,
                stream_port=stream_port,
                input_port=input_port,
                is_usb=is_usb,
                usb_device_id=usb_device_id,
                usb_udid=usb_udid,
                bitrate_kbps=bitrate_kbps,
            )
            # If H.264 stream stalls with 0 frames for 1.5s (e.g. iOS VideoToolbox session invalidated),
            # seamlessly fall back to classic VNC (5901) so the screen never hangs black.
            self._h264_watchdog.start(1500)
        else:
            self._is_h264_active = False
            if self._h264_client is not None:
                self._h264_client.stop()
            self._client = self._vnc_client
            self._vnc_client.start(host, port, is_usb=is_usb)

    def _on_h264_watchdog_timeout(self):
        if not self._is_h264_active or self._has_frame or not self._h264_fallback_params:
            return
        host, port, is_usb = self._h264_fallback_params
        self._h264_falling_back = True
        self._h264_cooldown_until = time.monotonic() + 60.0
        self._is_h264_active = False
        if self._h264_client is not None:
            self._h264_client.stop()
        self._client = self._vnc_client
        self._placeholder_text = "H.264 tạm treo — đang chuyển sang VNC..."
        self.update()
        self._vnc_client.start(host, port, is_usb=is_usb)

    def has_frame(self) -> bool:
        return self._has_frame

    def set_h264_bitrate(self, kbps: int):
        if self._h264_client is not None:
            self._h264_client.set_bitrate_kbps(kbps)

    def set_max_fps(self, max_fps: int):
        self._client.set_max_fps(max_fps)

    def set_wheel_sensitivity(self, sensitivity: float):
        try:
            self._wheel_sensitivity = max(0.3, min(2.5, float(sensitivity)))
        except (TypeError, ValueError):
            self._wheel_sensitivity = 1.0

    def consume_stats(self) -> tuple[int, int, float]:
        return self._client.consume_stats()

    def disconnect_vnc(self):
        self._h264_watchdog.stop()
        self._h264_falling_back = False
        self._h264_fallback_params = None
        self._button_mask = 0
        self._vnc_client.stop()
        if self._h264_client is not None:
            self._h264_client.stop()
        self._has_frame = False
        self.update()

    def is_connected(self) -> bool:
        return self._client.connected or self._h264_falling_back

    def release_modifiers(self):
        self._client.release_modifiers()

    def grab_iphone_image(self) -> QImage | None:
        return self._client.snapshot_image()

    def _on_frame_ready(self):
        if self._h264_watchdog.isActive():
            self._h264_watchdog.stop()
        self._h264_falling_back = False
        self._has_frame = True
        if not self._paint_pending:
            self._paint_pending = True
            self.update()

    def _image_draw_rect(self) -> QRect:
        fw, fh = self._client.fb_size
        w, h = self.width(), self.height()
        if fw <= 0 or fh <= 0 or w <= 0 or h <= 0:
            return QRect(0, 0, w, h)
        scale = min(w / fw, h / fh)
        dw = max(int(round(fw * scale)), 1)
        dh = max(int(round(fh * scale)), 1)
        dx = (w - dw) // 2
        dy = (h - dh) // 2
        return QRect(dx, dy, dw, dh)

    def _widget_to_fb(self, pos: QPoint) -> tuple[int, int]:
        fw, fh = self._client.fb_size
        r = self._image_draw_rect()
        if fw <= 0 or fh <= 0 or r.width() <= 0 or r.height() <= 0:
            return 0, 0
        fx = int((pos.x() - r.x()) * fw / r.width())
        fy = int((pos.y() - r.y()) * fh / r.height())
        return max(0, min(fx, fw - 1)), max(0, min(fy, fh - 1))

    def paintEvent(self, event):
        self._paint_pending = False
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#000000"))
        drew = self._client.draw_into(p, self._image_draw_rect()) if self._has_frame else False
        if not drew:
            p.setPen(QColor("#8b949e"))
            p.drawText(self.rect(), Qt.AlignCenter, self._placeholder_text)

        if self._dragging_files:
            p.fillRect(self.rect(), QColor(13, 17, 23, 200))
            pen = p.pen()
            pen.setColor(QColor("#10b981"))
            pen.setWidth(3)
            pen.setStyle(Qt.DashLine)
            p.setPen(pen)
            p.drawRoundedRect(self.rect().adjusted(8, 8, -8, -8), 12, 12)
            p.setPen(QColor("#34d399"))
            p.drawText(
                self.rect(),
                Qt.AlignCenter,
                "Thả Ảnh / Video / File vào đây\nTự động gửi qua USB vào Album Ảnh iPhone",
            )
        p.end()

    def _qt_buttons_to_mask(self, buttons) -> int:
        mask = 0
        if buttons & Qt.LeftButton:
            mask |= 1
        if buttons & Qt.MiddleButton:
            mask |= 2
        if buttons & Qt.RightButton:
            mask |= 4
        return mask

    def mousePressEvent(self, event):
        self.setFocus(Qt.MouseFocusReason)
        self._button_mask = self._qt_buttons_to_mask(event.buttons())
        x, y = self._widget_to_fb(event.position().toPoint())
        self._client.send_pointer(self._button_mask, x, y)
        event.accept()
        if self._interact_sync_handler:
            QTimer.singleShot(0, self._interact_sync_handler)

    def mouseReleaseEvent(self, event):
        self._button_mask = self._qt_buttons_to_mask(event.buttons())
        x, y = self._widget_to_fb(event.position().toPoint())
        self._client.send_pointer(self._button_mask, x, y)
        event.accept()

    def mouseMoveEvent(self, event):
        if self._button_mask != 0:
            x, y = self._widget_to_fb(event.position().toPoint())
            self._client.send_pointer(self._button_mask, x, y)
        event.accept()

    def wheelEvent(self, event):
        dy = event.angleDelta().y()
        if dy == 0 or not self._client.connected:
            return
        self._wheel_accum += dy
        self._wheel_anchor = self._widget_to_fb(event.position().toPoint())
        if not self._wheel_timer.isActive():
            self._wheel_timer.start(35)
        event.accept()

    def _flush_wheel_scroll(self):
        accum = self._wheel_accum
        self._wheel_accum = 0
        if accum == 0 or not self._client.connected or self._button_mask != 0 or self._wheel_swiping:
            return
        fb_w, fb_h = self._client.fb_size
        if fb_w <= 0 or fb_h <= 0:
            return

        # Standard Windows PC scroll: wheel down (accum < 0) -> finger swipes UP to reveal lower content / next TikTok
        notches = max(1.0, abs(accum) / 120.0)
        direction = -1 if accum < 0 else 1  # -1 = swipe up (scroll down), +1 = swipe down (scroll up)
        sens = self._wheel_sensitivity
        dist_ratio = min(0.56, (0.13 + (notches - 1.0) * 0.06) * sens)
        dist_px = max(36.0, fb_h * dist_ratio)

        # Keep swipe strictly inside safe interior (14%..86% Y) so top/bottom cursor positions never clip or trigger Control Center/Home
        ax, ay = self._wheel_anchor
        x = max(int(fb_w * 0.08), min(int(fb_w * 0.92), ax))
        min_y = int(fb_h * 0.14)
        max_y = int(fb_h * 0.86)
        if direction < 0:
            # Swiping UP: ensure enough room above start_y
            start_y = max(min(ay, max_y), int(min_y + dist_px))
            start_y = min(start_y, max_y)
            end_y = max(min_y, int(start_y - dist_px))
        else:
            # Swiping DOWN: ensure enough room below start_y
            start_y = min(max(ay, min_y), int(max_y - dist_px))
            start_y = max(start_y, min_y)
            end_y = min(max_y, int(start_y + dist_px))

        if abs(end_y - start_y) < 20:
            return

        client = self._client
        steps = 8 if notches <= 1.5 else 10
        step_sleep = 0.008  # ~64-80ms smooth inertial flick

        def _swipe_worker():
            self._wheel_swiping = True
            try:
                client.send_pointer(1, x, start_y)
                time.sleep(0.006)
                for i in range(1, steps + 1):
                    t = i / steps
                    # Smooth ease-out curve for natural iOS UIScrollView momentum
                    eased = 1.0 - (1.0 - t) * (1.0 - t)
                    cy = int(round(start_y + (end_y - start_y) * eased))
                    client.send_pointer(1, x, cy)
                    time.sleep(step_sleep)
                client.send_pointer(0, x, end_y)
            finally:
                self._wheel_swiping = False

        threading.Thread(target=_swipe_worker, daemon=True).start()

    def type_ascii_text(self, text: str) -> bool:
        """Stream printable ASCII directly via HID keystrokes (bypasses iOS UIPasteboard 'Allow Paste' dialog)."""
        if not text or not self._client.connected:
            return False
        client = self._client

        def _worker():
            with self._typing_lock:
                self._is_direct_typing = True
                try:
                    # Unconditionally release iOS Command/Shift/Alt modifiers first so keys aren't interpreted as shortcuts
                    for mod_ks in (0xFFE3, 0xFFE4, 0xFFE1, 0xFFE2, 0xFFE9, 0xFFEA):
                        client.send_key(mod_ks, False)
                    time.sleep(0.012)
                    shift_down = False
                    try:
                        for ch in text:
                            need_shift = ch in _SHIFTED_ASCII
                            if need_shift != shift_down:
                                client.send_key(0xFFE1, need_shift)
                                shift_down = need_shift
                                time.sleep(0.002)
                            ks = ord(ch)
                            client.send_key(ks, True)
                            time.sleep(0.0025)
                            client.send_key(ks, False)
                            time.sleep(0.0025)
                    finally:
                        if shift_down:
                            client.send_key(0xFFE1, False)
                finally:
                    self._is_direct_typing = False

        threading.Thread(target=_worker, daemon=True).start()
        return True

    def keyPressEvent(self, event):
        if self._is_direct_typing:
            event.accept()
            return
        has_ctrl = bool(event.modifiers() & Qt.ControlModifier)
        if has_ctrl and event.key() == Qt.Key_V:
            if event.isAutoRepeat():
                event.accept()
                return
            if self._paste_media_handler and self._paste_media_handler():
                self._swallow_v_release = True
                event.accept()
                return
            if self._direct_type_paste_handler and self._direct_type_paste_handler():
                self._swallow_v_release = True
                event.accept()
                return
            if self._pre_paste_text_handler:
                self._pre_paste_text_handler()
        if has_ctrl and (Qt.Key_A <= event.key() <= Qt.Key_Z):
            # If user held Ctrl before focusing fakeRemote window, ensure Left-Control (iOS Cmd) is down first
            if 0xFFE3 not in self._client._held_keys and 0xFFE4 not in self._client._held_keys:
                self._client.send_key(0xFFE3, True)
        ks = qt_event_to_keysym(event)
        if ks is not None:
            self._client.send_key(ks, True)
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event):
        if event.key() == Qt.Key_V and self._swallow_v_release:
            if not event.isAutoRepeat():
                self._swallow_v_release = False
            event.accept()
            return
        if self._is_direct_typing and event.key() in (Qt.Key_Control, Qt.Key_Shift):
            event.accept()
            return
        ks = qt_event_to_keysym(event)
        if ks is not None:
            self._client.send_key(ks, False)
            event.accept()
            return
        super().keyReleaseEvent(event)

    def focusOutEvent(self, event):
        self._client.release_modifiers()
        super().focusOutEvent(event)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            self._dragging_files = True
            self.update()

    def dragLeaveEvent(self, event):
        self._dragging_files = False
        self.update()

    def dropEvent(self, event):
        self._dragging_files = False
        self.update()
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            self.files_dropped.emit(paths)
