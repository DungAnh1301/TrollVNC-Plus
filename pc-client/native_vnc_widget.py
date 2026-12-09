import time
import zlib
import queue
import struct
import socket
import threading

from PySide6.QtCore import Qt, QRect, QPoint, QTimer, Signal
from PySide6.QtGui import QImage, QPainter, QColor, qRgb
from PySide6.QtWidgets import QWidget

from trollvnc_plus import usbmux_connect_device, usbmux_list_usb_devices

# RFB Encodings
ENC_RAW = 0
ENC_COPYRECT = 1
ENC_TIGHT = 7
ENC_COMPRESS_LEVEL_1 = -255  # -256 + 1 (fastest zlib for USB)
ENC_COMPRESS_LEVEL_4 = -252  # -256 + 4 (balanced for Wi-Fi)
ENC_JPEG_QUALITY_8 = -24     # -32 + 8 (sharp JPEG)
ENC_JPEG_QUALITY_7 = -25     # -32 + 7 (balanced crisp + cooler iPhone)
ENC_JPEG_QUALITY_6 = -26     # -32 + 6 (smooth & lightest for iPhone/Wi-Fi)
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


def _read_exact(stream, n: int) -> bytes:
    """Read exactly n bytes from a 256KB-buffered socket reader (1-2 syscalls/frame instead of ~85)."""
    if n <= 0:
        return b""
    data = stream.read(n)
    if data is None or len(data) == 0:
        raise ConnectionError("RFB socket closed")
    if len(data) == n:
        return data
    chunks = [data]
    got = len(data)
    while got < n:
        part = stream.read(n - got)
        if not part:
            raise ConnectionError("RFB socket closed")
        chunks.append(part)
        got += len(part)
    return b"".join(chunks)


def _read_compact_len(stream) -> int:
    b0 = _read_exact(stream, 1)[0]
    length = b0 & 0x7F
    if b0 & 0x80:
        b1 = _read_exact(stream, 1)[0]
        length |= (b1 & 0x7F) << 7
        if b1 & 0x80:
            b2 = _read_exact(stream, 1)[0]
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
        self._fb: QImage | None = None       # Front buffer (immutable snapshot swapped 1x/frame for zero UI lock wait)
        self._back_fb: QImage | None = None  # Back buffer (owned exclusively by RX thread, painted lock-free)
        self._fb_w = 0
        self._fb_h = 0
        self._sock: socket.socket | None = None
        self._rx_thread: threading.Thread | None = None
        self._tx_thread: threading.Thread | None = None
        self._held_keys: set[int] = set()
        self._zstreams = [zlib.decompressobj() for _ in range(4)]
        self._max_fps: int = 0  # 0 = unlimited; >0 = pace FramebufferUpdateRequest to reduce iPhone CPU/heat
        self._last_input_ts: float = 0.0
        self._stat_lock = threading.Lock()
        self._stat_frames = 0
        self._stat_bytes = 0
        self._stat_decode_ms = 0.0
        self._cur_frame_bytes = 0

    def consume_stats(self) -> tuple[int, int, float]:
        """Return (frames, bytes_rx, total_decode_ms) since last call and reset counters."""
        with self._stat_lock:
            f = self._stat_frames
            b = self._stat_bytes
            d = self._stat_decode_ms
            self._stat_frames = 0
            self._stat_bytes = 0
            self._stat_decode_ms = 0.0
        return f, b, d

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
        """Render pre-allocated front buffer (zero per-frame heap allocation; ~0.2ms lock)."""
        with self._fb_lock:
            if self._fb is None or self._fb.isNull():
                return False
            painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
            painter.drawImage(target_rect, self._fb)
            return True

    def set_max_fps(self, max_fps: int):
        self._max_fps = max(0, int(max_fps or 0))

    def start(
        self,
        host: str,
        port: int,
        is_usb: bool = True,
        usb_device_id: int | None = None,
        usb_udid: str | None = None,
        jpeg_quality: int | None = None,
        max_fps: int = 0,
    ):
        self.stop()
        self._stop.clear()
        self._max_fps = max(0, int(max_fps or 0))
        self._send_q = queue.Queue()
        self._held_keys.clear()
        self._rx_thread = threading.Thread(
            target=self._run,
            args=(host, port, is_usb, usb_device_id, usb_udid, jpeg_quality),
            daemon=True,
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
        self._last_input_ts = time.perf_counter()
        x = max(0, min(x, self._fb_w - 1))
        y = max(0, min(y, self._fb_h - 1))
        self._send_q.put(struct.pack(">BBHH", 5, button_mask & 0xFF, x, y))

    def send_key(self, keysym: int, down: bool):
        if self._stop.is_set():
            return
        self._last_input_ts = time.perf_counter()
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
                # Coalesce consecutive pointer moves with the SAME button mask (keep latest x,y; preserve clicks/wheels/keys)
                out: list[bytes] = [pkt]
                for _ in range(128):
                    if self._send_q.empty():
                        break
                    nxt = self._send_q.get_nowait()
                    if nxt is None:
                        return
                    if (
                        len(nxt) == 6
                        and nxt[0] == 5
                        and len(out[-1]) == 6
                        and out[-1][0] == 5
                        and out[-1][1] == nxt[1]
                        and not (nxt[1] & 24)
                    ):
                        out[-1] = nxt
                    else:
                        out.append(nxt)
                sock.sendall(out[0] if len(out) == 1 else b"".join(out))
        except OSError:
            pass

    def _init_fb(self, w: int, h: int):
        back = QImage(w, h, QImage.Format_RGB32)
        back.fill(Qt.black)
        self._back_fb = back
        front = back.copy()
        with self._fb_lock:
            self._fb_w = w
            self._fb_h = h
            self._fb = front
        self._on_resize(w, h)

    def _open_direct_usb_socket(self, device_id: int, port: int, udid: str | None) -> socket.socket:
        try:
            return usbmux_connect_device(device_id, port, timeout=4.0)
        except Exception:
            # USB device_id can change after cable wiggle/sleep -> refresh by UDID
            usb_devs = usbmux_list_usb_devices()
            cand = None
            if udid:
                for d in usb_devs:
                    if d.get("udid") == udid:
                        cand = d
                        break
            if cand is None and usb_devs:
                cand = usb_devs[0]
            if cand and cand.get("device_id") is not None:
                return usbmux_connect_device(cand["device_id"], port, timeout=4.0)
            raise

    def _run(
        self,
        host: str,
        port: int,
        is_usb: bool,
        usb_device_id: int | None,
        usb_udid: str | None,
        jpeg_quality: int | None,
    ):
        reason = "disconnected"
        sock: socket.socket | None = None
        rfile = None
        try:
            if is_usb and usb_device_id is not None:
                sock = self._open_direct_usb_socket(usb_device_id, port, usb_udid)
                sock.settimeout(4.0)
            else:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.settimeout(4.0)
                sock.connect((host, port))

            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 512 * 1024)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 * 1024)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                if hasattr(socket, "SIO_KEEPALIVE_VALS"):
                    sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 15000, 3000))
            except OSError:
                pass
            self._sock = sock
            rfile = sock.makefile("rb", buffering=262144)

            # 1. RFB handshake
            ver = _read_exact(rfile, 12)
            if not ver.startswith(b"RFB "):
                raise ConnectionError("Invalid RFB header")
            sock.sendall(b"RFB 003.008\n")

            nsec = _read_exact(rfile, 1)[0]
            if nsec == 0:
                raise ConnectionError("Server rejected connection")
            sec_types = _read_exact(rfile, nsec)
            if 1 not in sec_types:
                raise ConnectionError(f"Unsupported RFB security types: {list(sec_types)}")
            sock.sendall(b"\x01")
            auth_res = struct.unpack(">I", _read_exact(rfile, 4))[0]
            if auth_res != 0:
                raise ConnectionError("RFB authentication failed")

            # 2. ClientInit (shared=1) & ServerInit
            sock.sendall(b"\x01")
            init = _read_exact(rfile, 24)
            fb_w, fb_h = struct.unpack(">HH", init[0:4])
            name_len = struct.unpack(">I", init[20:24])[0]
            if name_len > 0:
                _read_exact(rfile, name_len)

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

            # 4. SetEncodings: Tight + CopyRect + Raw + DesktopSize + configurable JPEG quality + Compression level
            if jpeg_quality is not None:
                q = max(5, min(9, int(jpeg_quality)))
                jpeg_enc = -32 + q
            else:
                jpeg_enc = ENC_JPEG_QUALITY_7 if is_usb else ENC_JPEG_QUALITY_6
            encs = [
                ENC_TIGHT,
                ENC_COPYRECT,
                ENC_RAW,
                ENC_DESKTOP_SIZE,
                jpeg_enc,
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
            next_req_deadline = time.perf_counter()

            # 5. Main RFB Server -> Client message loop (buffered reader + zero-alloc dirty-rect double-buffer)
            while not self._stop.is_set():
                mtype = _read_exact(rfile, 1)[0]
                if mtype == 0:  # FramebufferUpdate
                    t_frame0 = time.perf_counter()
                    self._cur_frame_bytes = 4
                    _read_exact(rfile, 1)  # padding
                    nrects = struct.unpack(">H", _read_exact(rfile, 2))[0]
                    d_x0, d_y0 = 1_000_000, 1_000_000
                    d_x1, d_y1 = 0, 0
                    painter = QPainter(self._back_fb) if self._back_fb is not None else None
                    try:
                        for _ in range(nrects):
                            rx, ry, rw, rh, enc = struct.unpack(">HHHHi", _read_exact(rfile, 12))
                            self._cur_frame_bytes += 12
                            if enc == ENC_DESKTOP_SIZE:
                                if rw > 0 and rh > 0:
                                    if painter is not None:
                                        painter.end()
                                    self._init_fb(rw, rh)
                                    painter = QPainter(self._back_fb) if self._back_fb is not None else None
                                    d_x0, d_y0, d_x1, d_y1 = 0, 0, rw, rh
                            elif enc == ENC_RAW:
                                raw = _read_exact(rfile, rw * rh * 4)
                                self._cur_frame_bytes += len(raw)
                                if painter is not None:
                                    patch = QImage(raw, rw, rh, rw * 4, QImage.Format_RGB32)
                                    painter.drawImage(rx, ry, patch)
                                if rx < d_x0: d_x0 = rx
                                if ry < d_y0: d_y0 = ry
                                if rx + rw > d_x1: d_x1 = rx + rw
                                if ry + rh > d_y1: d_y1 = ry + rh
                            elif enc == ENC_COPYRECT:
                                sx, sy = struct.unpack(">HH", _read_exact(rfile, 4))
                                self._cur_frame_bytes += 4
                                if painter is not None and self._back_fb is not None:
                                    sub = self._back_fb.copy(sx, sy, rw, rh)
                                    painter.drawImage(rx, ry, sub)
                                if rx < d_x0: d_x0 = rx
                                if ry < d_y0: d_y0 = ry
                                if rx + rw > d_x1: d_x1 = rx + rw
                                if ry + rh > d_y1: d_y1 = ry + rh
                            elif enc == ENC_TIGHT:
                                self._decode_tight_rect(rfile, painter, rx, ry, rw, rh)
                                if rx < d_x0: d_x0 = rx
                                if ry < d_y0: d_y0 = ry
                                if rx + rw > d_x1: d_x1 = rx + rw
                                if ry + rh > d_y1: d_y1 = ry + rh
                            else:
                                raise ConnectionError(f"Unsupported RFB encoding: {enc}")
                    finally:
                        if painter is not None:
                            painter.end()

                    # Zero-alloc in-place dirty-rect blit into pre-allocated front buffer (eliminates 4MB/frame heap churn)
                    if self._back_fb is not None and d_x1 > d_x0 and d_y1 > d_y0:
                        dirty = QRect(d_x0, d_y0, d_x1 - d_x0, d_y1 - d_y0)
                        with self._fb_lock:
                            if self._fb is not None and self._fb.size() == self._back_fb.size():
                                fp = QPainter(self._fb)
                                fp.drawImage(dirty, self._back_fb, dirty)
                                fp.end()

                    dt_ms = (time.perf_counter() - t_frame0) * 1000.0
                    with self._stat_lock:
                        self._stat_frames += 1
                        self._stat_bytes += self._cur_frame_bytes
                        self._stat_decode_ms += dt_ms

                    # Pipeline immediately when uncapped OR during active user input (zero input lag!);
                    # otherwise pace next request from last_req_ts so RTT is not added on top of sleep.
                    cap = self._max_fps
                    now = time.perf_counter()
                    active_input = (now - self._last_input_ts) < 0.25
                    if cap <= 0 or active_input:
                        next_req_deadline = now
                        self._send_q.put(struct.pack(">BBHHHH", 3, 1, 0, 0, self._fb_w, self._fb_h))
                        self._on_frame()
                    else:
                        self._on_frame()
                        interval = 1.0 / cap
                        wait_s = (next_req_deadline + interval) - now
                        if wait_s > 0.002:
                            if self._stop.wait(wait_s):
                                break
                        next_req_deadline = time.perf_counter()
                        self._send_q.put(struct.pack(">BBHHHH", 3, 1, 0, 0, self._fb_w, self._fb_h))

                elif mtype == 1:  # SetColorMapEntries
                    _read_exact(rfile, 3)
                    ncolors = struct.unpack(">H", _read_exact(rfile, 2))[0]
                    _read_exact(rfile, ncolors * 6)
                elif mtype == 2:  # Bell
                    pass
                elif mtype == 3:  # ServerCutText (ignored — handled by UTF-8 USB Media API)
                    _read_exact(rfile, 3)
                    tlen = struct.unpack(">I", _read_exact(rfile, 4))[0]
                    if tlen > 0:
                        _read_exact(rfile, tlen)
                else:
                    raise ConnectionError(f"Unknown RFB server message: {mtype}")
        except Exception as e:
            reason = str(e)
        finally:
            self._stop.set()
            self._send_q.put(None)
            self._sock = None
            if rfile is not None:
                try:
                    rfile.close()
                except OSError:
                    pass
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            self._on_disconnected(reason)

    def _decode_tight_rect(self, stream, painter: QPainter | None, rx: int, ry: int, rw: int, rh: int):
        cc = _read_exact(stream, 1)[0]
        for i in range(4):
            if cc & (1 << i):
                self._zstreams[i] = zlib.decompressobj()

        sub = (cc >> 4) & 0x0F
        if sub == 0x08:  # FillCompression (3-byte TPIXEL RGB)
            rgb = _read_exact(stream, 3)
            if painter is not None:
                painter.fillRect(rx, ry, rw, rh, QColor(rgb[0], rgb[1], rgb[2]))
            return

        if sub == 0x09:  # JpegCompression
            jlen = _read_compact_len(stream)
            jdata = _read_exact(stream, jlen)
            self._cur_frame_bytes += jlen
            if painter is not None:
                img = QImage.fromData(jdata, "JPG")
                if not img.isNull():
                    painter.drawImage(rx, ry, img)
            return

        if sub & 0x08:
            raise ConnectionError(f"Unknown Tight subencoding: {sub}")

        # BasicCompression
        stream_id = (cc >> 4) & 0x03
        read_filter = bool(cc & 0x40)
        filter_id = _read_exact(stream, 1)[0] if read_filter else 0

        palette = None
        num_colors = 0
        if filter_id == 1:  # PaletteFilter
            num_colors = _read_exact(stream, 1)[0] + 1
            pal_bytes = _read_exact(stream, num_colors * 3)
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
            raw = _read_exact(stream, uncomp_len)
            self._cur_frame_bytes += len(raw)
        else:
            clen = _read_compact_len(stream)
            cdata = _read_exact(stream, clen)
            self._cur_frame_bytes += clen
            raw = self._zstreams[stream_id].decompress(cdata)

        if painter is None:
            return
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

        painter.drawImage(rx, ry, patch)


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
        pre_paste_text_handler=None,
        interact_sync_handler=None,
    ):
        super().__init__(parent)
        self._paste_media_handler = paste_media_handler
        self._pre_paste_text_handler = pre_paste_text_handler
        self._interact_sync_handler = interact_sync_handler
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.setAcceptDrops(True)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)

        self._client = NativeRFBClient(
            on_frame_cb=self._frame_ready.emit,
            on_resize_cb=self.fb_resized.emit,
            on_connected_cb=self.connected_signal.emit,
            on_disconnected_cb=self.disconnected_signal.emit,
        )
        self._frame_ready.connect(self._on_frame_ready)
        self._button_mask = 0
        self._last_move_ts = 0.0
        self._dragging_files = False
        self._placeholder_text = "Đang kết nối fakeRemote...\n\nGõ full bàn phím & kéo thả Ảnh / Video thẳng vào đây!"
        self._has_frame = False
        self._paint_pending = False

    def connect_to(
        self,
        host: str,
        port: int,
        is_usb: bool = True,
        usb_device_id: int | None = None,
        usb_udid: str | None = None,
        jpeg_quality: int | None = None,
        max_fps: int = 0,
    ):
        self._has_frame = False
        self._button_mask = 0
        self._placeholder_text = "Đang kết nối màn hình iPhone..."
        self.update()
        self._client.start(
            host,
            port,
            is_usb=is_usb,
            usb_device_id=usb_device_id,
            usb_udid=usb_udid,
            jpeg_quality=jpeg_quality,
            max_fps=max_fps,
        )

    def set_max_fps(self, max_fps: int):
        self._client.set_max_fps(max_fps)

    def disconnect_vnc(self):
        self._button_mask = 0
        self._client.stop()
        self._has_frame = False
        self.update()

    def is_connected(self) -> bool:
        return self._client.connected

    def consume_stats(self) -> tuple[int, int, float]:
        return self._client.consume_stats()

    def release_modifiers(self):
        self._client.release_modifiers()

    def grab_iphone_image(self) -> QImage | None:
        return self._client.snapshot_image()

    def _on_frame_ready(self):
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
        if self._interact_sync_handler:
            self._interact_sync_handler()
        self.setFocus(Qt.MouseFocusReason)
        self._button_mask = self._qt_buttons_to_mask(event.buttons())
        x, y = self._widget_to_fb(event.position().toPoint())
        self._client.send_pointer(self._button_mask, x, y)
        event.accept()

    def mouseReleaseEvent(self, event):
        self._button_mask = self._qt_buttons_to_mask(event.buttons())
        x, y = self._widget_to_fb(event.position().toPoint())
        self._client.send_pointer(self._button_mask, x, y)
        event.accept()

    def mouseMoveEvent(self, event):
        if self._button_mask != 0:
            now = time.monotonic()
            if now - self._last_move_ts >= 0.008:  # cap drag stream to ~120Hz (smooth touch, zero HID queue backlog)
                self._last_move_ts = now
                x, y = self._widget_to_fb(event.position().toPoint())
                self._client.send_pointer(self._button_mask, x, y)
        event.accept()

    def wheelEvent(self, event):
        dy = event.angleDelta().y()
        if dy == 0:
            return
        bit = 8 if dy > 0 else 16
        x, y = self._widget_to_fb(event.position().toPoint())
        self._client.send_pointer(self._button_mask | bit, x, y)
        self._client.send_pointer(self._button_mask, x, y)
        event.accept()

    def keyPressEvent(self, event):
        has_ctrl = bool(event.modifiers() & Qt.ControlModifier)
        if has_ctrl and event.key() == Qt.Key_V:
            if self._paste_media_handler and self._paste_media_handler():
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
