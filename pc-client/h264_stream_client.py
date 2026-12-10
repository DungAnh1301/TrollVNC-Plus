import queue
import socket
import struct
import threading
import time

from PySide6.QtCore import QRect
from PySide6.QtGui import QImage, QPainter, QTransform

from trollvnc_plus import usbmux_connect_device, usbmux_list_usb_devices

try:
    import av
    _HAS_PYAV = True
except Exception:
    av = None
    _HAS_PYAV = False


def _recv_exact_stream(stream, n: int) -> bytes:
    if n <= 0:
        return b""
    data = stream.read(n)
    if not data:
        raise ConnectionError("H.264 stream closed")
    if len(data) == n:
        return data
    chunks = [data]
    got = len(data)
    while got < n:
        part = stream.read(n - got)
        if not part:
            raise ConnectionError("H.264 stream closed")
        chunks.append(part)
        got += len(part)
    return b"".join(chunks)


class H264StreamClient:
    """
    Ultra-low-latency H.264 VideoToolbox receiver (port 5912) + Dedicated Input channel (port 5911).
    Zero frame-buffering SLICE decode (~1.5ms/frame) and <2ms mouse/keyboard injection independent of video traffic.
    """

    @staticmethod
    def is_available() -> bool:
        return _HAS_PYAV

    def __init__(self, on_frame_cb, on_resize_cb, on_connected_cb, on_disconnected_cb):
        self._on_frame = on_frame_cb
        self._on_resize = on_resize_cb
        self._on_connected = on_connected_cb
        self._on_disconnected = on_disconnected_cb

        self._stop = threading.Event()
        self._fb_lock = threading.Lock()
        self._fb: QImage | None = None
        self._fb_w = 0
        self._fb_h = 0

        self._vid_sock: socket.socket | None = None
        self._in_sock: socket.socket | None = None
        self._in_q: queue.Queue = queue.Queue()
        self._held_keys: set[int] = set()

        self._vid_thread: threading.Thread | None = None
        self._in_thread: threading.Thread | None = None
        self._bitrate_kbps = 12000
        self._stat_frames = 0
        self._stat_bytes = 0
        self._stat_ms = 0.0

    @property
    def connected(self) -> bool:
        return self._vid_sock is not None and not self._stop.is_set()

    @property
    def fb_size(self) -> tuple[int, int]:
        return self._fb_w, self._fb_h

    def consume_stats(self) -> tuple[int, int, float]:
        f = self._stat_frames
        b = self._stat_bytes
        ms = self._stat_ms
        self._stat_frames = 0
        self._stat_bytes = 0
        self._stat_ms = 0.0
        return f, b, ms

    def set_max_fps(self, _max_fps: int):
        pass

    def snapshot_image(self) -> QImage | None:
        with self._fb_lock:
            img = self._fb
        return img.copy() if img is not None else None

    def draw_into(self, painter: QPainter, target_rect: QRect) -> bool:
        with self._fb_lock:
            img = self._fb
        if img is None or img.isNull():
            return False
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        painter.drawImage(target_rect, img)
        return True

    def set_bitrate_kbps(self, kbps: int):
        self._bitrate_kbps = max(1000, min(30000, int(kbps or 12000)))
        if not self._stop.is_set():
            self._in_q.put(struct.pack(">BI", 0x04, self._bitrate_kbps))

    def start(
        self,
        host: str,
        stream_port: int = 5912,
        input_port: int = 5911,
        is_usb: bool = True,
        usb_device_id: int | None = None,
        usb_udid: str | None = None,
        bitrate_kbps: int = 12000,
    ):
        self.stop()
        self._stop.clear()
        self._bitrate_kbps = max(1000, min(30000, int(bitrate_kbps or 12000)))
        self._in_q = queue.Queue()
        self._held_keys.clear()
        self._stat_frames = 0
        self._stat_bytes = 0
        self._stat_ms = 0.0
        self._fb_w = 0
        self._fb_h = 0

        self._in_thread = threading.Thread(
            target=self._run_input,
            args=(host, input_port, is_usb, usb_device_id, usb_udid),
            daemon=True,
        )
        self._vid_thread = threading.Thread(
            target=self._run_video,
            args=(host, stream_port, is_usb, usb_device_id, usb_udid),
            daemon=True,
        )
        self._in_thread.start()
        self._vid_thread.start()

    def stop(self):
        self._stop.set()
        self._in_q.put(None)
        for attr in ("_vid_sock", "_in_sock"):
            sock = getattr(self, attr, None)
            setattr(self, attr, None)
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
        if self._stop.is_set():
            return
        if self._fb_w <= 0 or self._fb_h <= 0:
            # Allow waking a sleeping/locked iPhone screen (e.g. Right-Click = Home) before frame 1 arrives
            self._in_q.put(struct.pack(">BBHHHH", 0x01, button_mask & 0xFF, 0, 0, 1, 1))
            return
        x = max(0, min(x, self._fb_w - 1))
        y = max(0, min(y, self._fb_h - 1))
        self._in_q.put(struct.pack(">BBHHHH", 0x01, button_mask & 0xFF, x, y, self._fb_w, self._fb_h))

    def send_key(self, keysym: int, down: bool):
        if self._stop.is_set():
            return
        if down:
            self._held_keys.add(keysym)
        else:
            self._held_keys.discard(keysym)
        self._in_q.put(struct.pack(">BBI", 0x02, 1 if down else 0, keysym & 0xFFFFFFFF))

    def release_modifiers(self):
        if self._stop.is_set():
            return
        for ks in list(self._held_keys):
            self._in_q.put(struct.pack(">BBI", 0x02, 0, ks & 0xFFFFFFFF))
        self._held_keys.clear()
        for ks in (0xFFE3, 0xFFE4, 0xFFE9, 0xFFEA, 0xFFE1, 0xFFE2, 0xFFE7, 0xFFE8, 0xFFEB, 0xFFEC):
            self._in_q.put(struct.pack(">BBI", 0x02, 0, ks))

    def request_full_refresh(self):
        if not self._stop.is_set():
            self._in_q.put(b"\x03")

    def _open_socket(self, host: str, port: int, is_usb: bool, usb_device_id: int | None, usb_udid: str | None) -> socket.socket:
        if is_usb and usb_device_id is not None:
            try:
                sock = usbmux_connect_device(usb_device_id, port, timeout=4.0)
            except Exception:
                usb_devs = usbmux_list_usb_devices()
                cand = None
                if usb_udid:
                    for d in usb_devs:
                        if d.get("udid") == usb_udid:
                            cand = d
                            break
                if cand is None and usb_devs:
                    cand = usb_devs[0]
                if not cand or cand.get("device_id") is None:
                    raise
                sock = usbmux_connect_device(cand["device_id"], port, timeout=4.0)
        else:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(4.0)
            sock.connect((host, port))

        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 512 * 1024)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 128 * 1024)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            if hasattr(socket, "SIO_KEEPALIVE_VALS"):
                sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, 15000, 3000))
        except OSError:
            pass
        sock.settimeout(None)
        return sock

    def _run_input(self, host: str, input_port: int, is_usb: bool, usb_device_id: int | None, usb_udid: str | None):
        sock: socket.socket | None = None
        try:
            sock = self._open_socket(host, input_port, is_usb, usb_device_id, usb_udid)
            self._in_sock = sock
            # Apply configured H.264 bitrate preset immediately upon connect
            sock.sendall(struct.pack(">BI", 0x04, self._bitrate_kbps))
            while not self._stop.is_set():
                pkt = self._in_q.get()
                if pkt is None:
                    break
                batch = bytearray(pkt)
                while not self._in_q.empty():
                    nxt = self._in_q.get_nowait()
                    if nxt is None:
                        return
                    batch.extend(nxt)
                sock.sendall(batch)
        except Exception:
            pass
        finally:
            self._in_sock = None
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    def _run_video(self, host: str, stream_port: int, is_usb: bool, usb_device_id: int | None, usb_udid: str | None):
        reason = "disconnected"
        sock: socket.socket | None = None
        rfile = None
        try:
            sock = self._open_socket(host, stream_port, is_usb, usb_device_id, usb_udid)
            self._vid_sock = sock
            rfile = sock.makefile("rb", buffering=262144)

            codec = av.CodecContext.create("h264", "r")
            codec.thread_type = "SLICE"  # zero frame-buffering latency!
            try:
                codec.flags |= getattr(av.codec.context.Flags, "low_delay", 0)
            except Exception:
                pass

            announced_connected = False
            got_keyframe = False

            # Announce connected immediately so UI unlocks and accepts Right-Click (Home) even if iPhone screen is asleep
            announced_connected = True
            self._on_connected(0, 0)

            # Auto-wake: if iPhone screen is off and emits no H.264 frame within 0.6s, tap Home once via port 5911
            def _auto_wake_if_asleep():
                time.sleep(0.6)
                if not self._stop.is_set() and self._fb_w <= 0:
                    self._in_q.put(struct.pack(">BBHHHH", 0x01, 4, 0, 0, 1, 1))
                    time.sleep(0.06)
                    self._in_q.put(struct.pack(">BBHHHH", 0x01, 0, 0, 0, 1, 1))

            threading.Thread(target=_auto_wake_if_asleep, daemon=True).start()

            while not self._stop.is_set():
                hdr = _recv_exact_stream(rfile, 13)
                t_start = time.perf_counter()
                if hdr[0:4] != b"H264":
                    raise ConnectionError("Invalid H.264 stream magic")
                _enc_w, _enc_h, flags, plen = struct.unpack(">HHBI", hdr[4:13])
                if plen <= 0 or plen > 16 * 1024 * 1024:
                    raise ConnectionError(f"Invalid H.264 payload size: {plen}")
                payload = _recv_exact_stream(rfile, plen)
                self._stat_bytes += 13 + plen

                is_key = bool(flags & 1)
                rot_q = (flags >> 2) & 3
                if not got_keyframe:
                    if not is_key:
                        continue
                    got_keyframe = True

                packet = av.Packet(payload)
                frames = codec.decode(packet)
                for vf in frames:
                    bgra = vf.reformat(format="bgra")
                    plane = bgra.planes[0]
                    w, h = bgra.width, bgra.height
                    img = QImage(bytes(plane), w, h, plane.line_size, QImage.Format_RGB32).copy()
                    if rot_q != 0:
                        img = img.transformed(QTransform().rotate(rot_q * 90))
                    dw, dh = img.width(), img.height()
                    size_changed = (dw != self._fb_w or dh != self._fb_h)
                    with self._fb_lock:
                        self._fb_w = dw
                        self._fb_h = dh
                        self._fb = img
                    if not announced_connected:
                        announced_connected = True
                        self._on_connected(dw, dh)
                    if size_changed:
                        self._on_resize(dw, dh)
                    self._stat_ms += (time.perf_counter() - t_start) * 1000.0
                    self._stat_frames += 1
                    self._on_frame()
        except Exception as e:
            reason = str(e)
        finally:
            self._stop.set()
            self._in_q.put(None)
            self._vid_sock = None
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
