import queue
import socket
import struct
import threading
import time

from PySide6.QtCore import QRect
from PySide6.QtGui import QImage, QPainter, QTransform

from trollvnc_plus import usbmux_connect_device, usbmux_list_usb_devices
from diagnostic_log import diag, diag_exception, device_tag, new_session_id

try:
    import av
    _HAS_PYAV = True
except Exception:
    av = None
    _HAS_PYAV = False


def _recv_exact_stream(sock, n: int, progress_cb=None) -> bytes:
    # Read directly so closing the socket cancels a blocked Windows recv.
    # A makefile() wrapper retains the handle until its own reader closes.
    if progress_cb is not None:
        progress_cb(0, n)
    if n <= 0:
        return b""
    data = sock.recv(n)
    if not data:
        raise ConnectionError("H.264 stream closed")
    if progress_cb is not None:
        progress_cb(len(data), n)
    if len(data) == n:
        return data
    chunks = [data]
    got = len(data)
    while got < n:
        part = sock.recv(n - got)
        if not part:
            raise ConnectionError("H.264 stream closed")
        chunks.append(part)
        got += len(part)
        if progress_cb is not None:
            progress_cb(got, n)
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

        self._session_lock = threading.RLock()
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
        self._diag_session_id = None
        self._diag_state = {}
        self._diag_attempts = []
        self._diag_video_session_id = None
        self._diag_input_session_id = None
        self._diag_local = threading.local()

    def diagnostic_callback_session_id(self):
        return getattr(self._diag_local, "session_id", None)

    def diagnostic_snapshot(self) -> dict:
        """Best-effort observations only; never changes connection/timeout decisions."""
        try:
            return self._diagnostic_snapshot()
        except Exception as exc:
            diag_exception("h264.snapshot_failed", exc)
            return {"session_id": self._diag_session_id, "snapshot_error_type": type(exc).__name__}

    def _diagnostic_snapshot(self) -> dict:
        now = time.monotonic()
        state = dict(self._diag_state)
        for key in ("started", "last_receive", "last_frame", "last_input_event",
                    "last_input_sent", "video_stage_since", "input_stage_since", "read_started"):
            value = state.pop(key, None)
            state[key + "_age_s"] = round(now - value, 3) if value is not None else None
        state.update(
            session_id=self._diag_session_id, video_session_id=self._diag_video_session_id,
            input_session_id=self._diag_input_session_id, connected=self.connected,
            video_socket_present=self._vid_sock is not None, input_socket_present=self._in_sock is not None,
            stop_set=self._stop.is_set(), queue_depth=self._in_q.qsize(),
            video_thread_alive=bool(self._vid_thread and self._vid_thread.is_alive()),
            input_thread_alive=bool(self._in_thread and self._in_thread.is_alive()),
            video_session_mismatch=self._diag_video_session_id not in (None, self._diag_session_id),
            input_session_mismatch=self._diag_input_session_id not in (None, self._diag_session_id),
            framebuffer_size=[self._fb_w, self._fb_h],
            recent_threads=[{"session_id": sid, "video_alive": vt.is_alive(), "input_alive": it.is_alive(),
                             "video_stage": st.get("video_stage"), "input_stage": st.get("input_stage")}
                            for sid, st, vt, it in list(self._diag_attempts)],
        )
        return state

    @staticmethod
    def _diag_stage(state, channel, stage):
        state[channel + "_stage"] = stage
        state[channel + "_stage_since"] = time.monotonic()

    def _diag_input_event(self, kind):
        state = self._diag_state
        state["input_events_total"] = state.get("input_events_total", 0) + 1
        key = "input_events_" + kind
        state[key] = state.get(key, 0) + 1
        state["last_input_event"] = time.monotonic()
        if self._stop.is_set():
            state["input_events_while_stopped"] = state.get("input_events_while_stopped", 0) + 1

    @property
    def connected(self) -> bool:
        # Input may still be opening when video arrives. An exited sender is
        # never healthy, even if the video socket is still blocked in read().
        return bool(self._vid_sock is not None and not self._stop.is_set()
                    and self._in_thread and self._in_thread.is_alive())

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
        diag("h264.bitrate_requested", session_id=self._diag_session_id, kbps=self._bitrate_kbps)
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
        sid = new_session_id("h264")
        state = {"started": time.monotonic(), "video_stage": "scheduled", "input_stage": "scheduled",
                 "frames_total": 0, "packets_total": 0, "keyframes_total": 0, "receive_bytes_total": 0,
                 "input_sent_bytes_total": 0, "input_sent_batches_total": 0}
        with self._session_lock:
            self._diag_session_id = sid
            self._diag_state = state
            self._diag_video_session_id = self._diag_input_session_id = None
            # Old workers can outlive stop() while connecting or decoding.
            # Never re-arm their event or allow them to consume fresh input.
            self._stop = threading.Event()
            self._in_q = queue.Queue()
        diag("h264.start", session_id=sid, mode="usb" if is_usb else "wifi", host=host,
             stream_port=stream_port, input_port=input_port, usb_device_id=usb_device_id,
             device=device_tag(usb_udid), bitrate_kbps=bitrate_kbps,
             previous_threads_alive=any(vt.is_alive() or it.is_alive() for _, _, vt, it in self._diag_attempts))
        self._bitrate_kbps = max(1000, min(30000, int(bitrate_kbps or 12000)))
        self._held_keys.clear()
        self._stat_frames = 0
        self._stat_bytes = 0
        self._stat_ms = 0.0
        self._fb_w = 0
        self._fb_h = 0

        self._in_thread = threading.Thread(
            target=self._run_input,
            args=(host, input_port, is_usb, usb_device_id, usb_udid, sid, state),
            daemon=True,
        )
        self._vid_thread = threading.Thread(
            target=self._run_video,
            args=(host, stream_port, is_usb, usb_device_id, usb_udid, sid, state),
            daemon=True,
        )
        self._diag_attempts = (self._diag_attempts + [(sid, state, self._vid_thread, self._in_thread)])[-8:]
        self._in_thread.start()
        self._vid_thread.start()

    def stop(self):
        diag("h264.stop_requested", **self.diagnostic_snapshot())
        self._end_session(self._diag_session_id)

    def _end_session(self, sid, reason=None, reason_code=None):
        """End both channels exactly once. Manual stops don't report a failure."""
        with self._session_lock:
            if sid != self._diag_session_id or self._stop.is_set():
                return
            self._stop.set()
            self._in_q.put(None)
            sockets = (self._vid_sock, self._in_sock)
            self._vid_sock = self._in_sock = None
        for sock in sockets:
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass
        with self._session_lock:
            if reason is None or sid != self._diag_session_id:
                return
            diag("h264.disconnected_callback", session_id=sid, current_session_id=self._diag_session_id,
                 stale_session=False, reason_code=reason_code)
            try:
                self._on_disconnected(reason)
            except Exception as exc:
                diag_exception("h264.disconnected_callback_exception", exc, session_id=sid)

    def send_pointer(self, button_mask: int, x: int, y: int):
        self._diag_input_event("pointer")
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
        self._diag_input_event("key")
        if self._stop.is_set():
            return
        if down:
            self._held_keys.add(keysym)
        else:
            self._held_keys.discard(keysym)
        self._in_q.put(struct.pack(">BBI", 0x02, 1 if down else 0, keysym & 0xFFFFFFFF))

    def release_modifiers(self):
        self._diag_input_event("release_modifiers")
        if self._stop.is_set():
            return
        for ks in list(self._held_keys):
            self._in_q.put(struct.pack(">BBI", 0x02, 0, ks & 0xFFFFFFFF))
        self._held_keys.clear()
        for ks in (0xFFE3, 0xFFE4, 0xFFE9, 0xFFEA, 0xFFE1, 0xFFE2, 0xFFE7, 0xFFE8, 0xFFEB, 0xFFEC):
            self._in_q.put(struct.pack(">BBI", 0x02, 0, ks))

    def request_full_refresh(self):
        self._diag_input_event("refresh")
        if not self._stop.is_set():
            self._in_q.put(b"\x03")

    def _open_socket(self, host: str, port: int, is_usb: bool, usb_device_id: int | None, usb_udid: str | None, sid=None, channel=None) -> socket.socket:
        opened_at = time.monotonic()
        diag("h264.socket_open_begin", session_id=sid, channel=channel, mode="usb" if is_usb else "wifi",
             host=host, port=port, usb_device_id=usb_device_id, device=device_tag(usb_udid))
        if is_usb and usb_device_id is not None:
            try:
                sock = usbmux_connect_device(usb_device_id, port, timeout=4.0)
            except Exception as exc:
                diag_exception("h264.socket_open_initial_failed", exc, session_id=sid, channel=channel,
                               usb_device_id=usb_device_id, device=device_tag(usb_udid))
                usb_devs = usbmux_list_usb_devices()
                cand = None
                if usb_udid:
                    for d in usb_devs:
                        if d.get("udid") == usb_udid:
                            cand = d
                            break
                if not usb_udid and usb_devs:
                    cand = usb_devs[0]
                    diag("h264.usb_fallback_first_device", level="WARNING", session_id=sid, channel=channel,
                         requested_device=device_tag(usb_udid), selected_device=device_tag(cand.get("udid")),
                         selected_device_id=cand.get("device_id"))
                if not cand or cand.get("device_id") is None:
                    diag("h264.usb_target_missing", level="WARNING", session_id=sid, channel=channel,
                         requested_device=device_tag(usb_udid), candidate_count=len(usb_devs))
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
        diag("h264.socket_open_ok", session_id=sid, channel=channel, port=port,
             elapsed_ms=round((time.monotonic() - opened_at) * 1000, 2), read_timeout_s=None)
        return sock

    def _run_input(self, host: str, input_port: int, is_usb: bool, usb_device_id: int | None, usb_udid: str | None, sid, state):
        sock: socket.socket | None = None
        reason = "Input channel ended"
        with self._session_lock:
            if sid != self._diag_session_id or self._stop.is_set():
                return
            self._diag_input_session_id = sid
            stop, in_q = self._stop, self._in_q
        self._diag_local.session_id = sid
        self._diag_stage(state, "input", "socket_open")
        diag("h264.input_thread_begin", session_id=sid, current_session_id=self._diag_session_id)
        try:
            sock = self._open_socket(host, input_port, is_usb, usb_device_id, usb_udid, sid, "input")
            with self._session_lock:
                if stop.is_set():
                    sock.close()
                    return
                self._in_sock = sock
            # Apply configured H.264 bitrate preset immediately upon connect
            self._diag_stage(state, "input", "send_initial_bitrate")
            sock.sendall(struct.pack(">BI", 0x04, self._bitrate_kbps))
            state["last_input_sent"] = time.monotonic()
            diag("h264.input_ready", session_id=sid, current_session_id=self._diag_session_id)
            while not stop.is_set():
                self._diag_stage(state, "input", "queue_wait")
                pkt = in_q.get()
                if pkt is None:
                    break
                batch = bytearray(pkt)
                while not in_q.empty():
                    nxt = in_q.get_nowait()
                    if nxt is None:
                        return
                    batch.extend(nxt)
                self._diag_stage(state, "input", "socket_send")
                sock.sendall(batch)
                state["last_input_sent"] = time.monotonic()
                state["input_sent_bytes_total"] += len(batch)
                state["input_sent_batches_total"] += 1
                if state["input_sent_batches_total"] == 1:
                    diag("h264.input_first_batch_sent", session_id=sid, byte_count=len(batch))
        except Exception as exc:
            reason = str(exc)
            state["input_error_type"] = type(exc).__name__
            diag_exception("h264.input_exception", exc, session_id=sid, current_session_id=self._diag_session_id,
                           stage=state.get("input_stage"), stop_set=stop.is_set(),
                           reason_code="input_failed_while_stopping" if stop.is_set() else "input_channel_failed")
        finally:
            diag("h264.input_thread_end", level="WARNING" if not stop.is_set() else "INFO",
                 session_id=sid, current_session_id=self._diag_session_id, stage=state.get("input_stage"),
                 socket_is_current=self._in_sock is sock, stale_session=sid != self._diag_session_id,
                 video_socket_present=self._vid_sock is not None, stop_set=stop.is_set())
            self._diag_stage(state, "input", "ended")
            self._end_session(sid, reason, "input_channel_failed")

    def _run_video(self, host: str, stream_port: int, is_usb: bool, usb_device_id: int | None, usb_udid: str | None, sid, state):
        reason = "disconnected"
        reason_code = "loop_stopped"
        sock: socket.socket | None = None
        with self._session_lock:
            if sid != self._diag_session_id or self._stop.is_set():
                return
            self._diag_video_session_id = sid
            stop, in_q = self._stop, self._in_q
        self._diag_local.session_id = sid
        self._diag_stage(state, "video", "socket_open")
        diag("h264.video_thread_begin", session_id=sid, current_session_id=self._diag_session_id)

        def _read_progress(got, expected):
            previous = state.get("read_received_bytes", 0) if got else 0
            state["read_expected_bytes"] = expected
            state["read_received_bytes"] = got
            if not got:
                state["read_started"] = time.monotonic()
            else:
                state["last_receive"] = time.monotonic()
                state["receive_bytes_total"] += got - previous

        try:
            sock = self._open_socket(host, stream_port, is_usb, usb_device_id, usb_udid, sid, "video")
            with self._session_lock:
                if stop.is_set():
                    sock.close()
                    return
                self._vid_sock = sock
            self._diag_stage(state, "video", "decoder_create")
            codec = av.CodecContext.create("h264", "r")
            codec.thread_type = "SLICE"  # zero frame-buffering latency!
            try:
                codec.flags |= getattr(av.codec.context.Flags, "low_delay", 0)
            except Exception:
                pass

            got_keyframe = False

            # Announce connected immediately so UI unlocks and accepts Right-Click (Home) even if iPhone screen is asleep
            with self._session_lock:
                if stop.is_set():
                    return
                diag("h264.connected_callback", session_id=sid, current_session_id=self._diag_session_id,
                     before_first_frame=True, input_socket_present=self._in_sock is not None)
                self._on_connected(0, 0)

            # Auto-wake: if iPhone screen is off and emits no H.264 frame within 0.6s, tap Home once via port 5911
            def _auto_wake_if_asleep():
                if not stop.wait(0.6) and self._fb_w <= 0:
                    diag("h264.auto_wake_requested", session_id=sid, current_session_id=self._diag_session_id,
                         stale_session=sid != self._diag_session_id)
                    in_q.put(struct.pack(">BBHHHH", 0x01, 4, 0, 0, 1, 1))
                    if not stop.wait(0.06):
                        in_q.put(struct.pack(">BBHHHH", 0x01, 0, 0, 0, 1, 1))

            threading.Thread(target=_auto_wake_if_asleep, daemon=True).start()

            while not stop.is_set():
                self._diag_stage(state, "video", "read_header")
                hdr = _recv_exact_stream(sock, 13, _read_progress)
                t_start = time.perf_counter()
                if hdr[0:4] != b"H264":
                    raise ConnectionError("Invalid H.264 stream magic")
                _enc_w, _enc_h, flags, plen = struct.unpack(">HHBI", hdr[4:13])
                state["headers_total"] = state.get("headers_total", 0) + 1
                if state["headers_total"] == 1:
                    diag("h264.first_header", session_id=sid, payload_bytes=plen, encoded_size=[_enc_w, _enc_h])
                if plen <= 0 or plen > 16 * 1024 * 1024:
                    raise ConnectionError(f"Invalid H.264 payload size: {plen}")
                self._diag_stage(state, "video", "read_payload")
                payload = _recv_exact_stream(sock, plen, _read_progress)
                with self._session_lock:
                    if stop.is_set():
                        return
                    self._stat_bytes += 13 + plen
                state["packets_total"] += 1
                if state["packets_total"] == 1:
                    diag("h264.first_packet", session_id=sid, payload_bytes=plen, encoded_size=[_enc_w, _enc_h])

                is_key = bool(flags & 1)
                if is_key:
                    state["keyframes_total"] += 1
                rot_q = (flags >> 2) & 3
                if not got_keyframe:
                    if not is_key:
                        state["packets_skipped_before_keyframe"] = state.get("packets_skipped_before_keyframe", 0) + 1
                        continue
                    got_keyframe = True
                    state["got_keyframe"] = True
                    diag("h264.first_keyframe", session_id=sid, packets_before=state["packets_total"] - 1)

                self._diag_stage(state, "video", "decode")
                packet = av.Packet(payload)
                frames = codec.decode(packet)
                for vf in frames:
                    self._diag_stage(state, "video", "convert_image")
                    bgra = vf.reformat(format="bgra")
                    plane = bgra.planes[0]
                    w, h = bgra.width, bgra.height
                    img = QImage(bytes(plane), w, h, plane.line_size, QImage.Format_RGB32).copy()
                    if rot_q != 0:
                        img = img.transformed(QTransform().rotate(rot_q * 90))
                    dw, dh = img.width(), img.height()
                    with self._session_lock:
                        if stop.is_set():
                            return
                        size_changed = (dw != self._fb_w or dh != self._fb_h)
                        self._diag_stage(state, "video", "framebuffer_publish")
                        with self._fb_lock:
                            self._fb_w = dw
                            self._fb_h = dh
                            self._fb = img
                        if size_changed:
                            diag("h264.resize_callback", session_id=sid, current_session_id=self._diag_session_id,
                                 size=[dw, dh], rotation_quarters=rot_q)
                            self._on_resize(dw, dh)
                        self._stat_ms += (time.perf_counter() - t_start) * 1000.0
                        self._stat_frames += 1
                        state["frames_total"] += 1
                        state["last_frame"] = time.monotonic()
                        if state["frames_total"] == 1:
                            diag("h264.first_frame", session_id=sid, current_session_id=self._diag_session_id,
                                 size=[dw, dh], elapsed_ms=round((time.monotonic() - state["started"]) * 1000, 2))
                        self._diag_stage(state, "video", "frame_callback")
                        self._on_frame()
        except Exception as e:
            reason = str(e)
            reason_code = "video_failed_while_stopping" if stop.is_set() else "video_channel_failed"
            state["video_error_type"] = type(e).__name__
            diag_exception("h264.video_exception", e, session_id=sid, current_session_id=self._diag_session_id,
                           stage=state.get("video_stage"), reason_code=reason_code, stop_set=stop.is_set(),
                           read_expected_bytes=state.get("read_expected_bytes"),
                           read_received_bytes=state.get("read_received_bytes"))
        finally:
            diag("h264.video_thread_end", session_id=sid, current_session_id=self._diag_session_id,
                 stale_session=sid != self._diag_session_id, socket_is_current=self._vid_sock is sock,
                 stage=state.get("video_stage"), reason_code=reason_code, frames_total=state["frames_total"],
                 packets_total=state["packets_total"], stop_set=stop.is_set())
            self._diag_stage(state, "video", "cleanup")
            self._end_session(sid, reason, reason_code)
            self._diag_stage(state, "video", "ended")
