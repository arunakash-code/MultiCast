"""
MultiCast network layer (Windows side). Same wire format as the Android app, and compatible with StormCast.

  * search()        finds MultiCast receivers (UDP 47810) and StormCast receivers (UDP 47800) on the Wi-Fi
  * Responder       answers searches so other devices can find this PC
  * FanOutSender    sends one encoded stream (Annex-B video + ADTS audio from FFmpeg) to many receivers at once;
                    every receiver has its own queue, so a slow one skips frames without holding back the others
  * GridReceiver    accepts several senders at once and shows each one in its own ffplay window, arranged
                    in a grid on one monitor, one sender per monitor, or one sender full screen

Stream: "TVC1" | int32 len | json, then packets: u8 type | u8 flags | i64 pts_us | i32 len | payload
  1 VIDEO_CONFIG = i32 w | i32 h | parameter sets,  2 VIDEO_FRAME (flags&1 = key),
  3 AUDIO_CONFIG = i32 rate | i32 channels | AudioSpecificConfig,  4 AUDIO_FRAME = raw AAC
"""
import itertools
import json
import os
import queue
import socket
import struct
import subprocess
import threading
import time

import winmon

MC_DISCOVERY, MC_STREAM = 47810, 47811        # MultiCast
SC_DISCOVERY, SC_STREAM = 47800, 47801        # StormCast (older app, still supported)
MC_QUERY, SC_QUERY = b"MULTICAST?", b"TVCAST?"
MAGIC = b"TVC1"
VIDEO_CONFIG, VIDEO_FRAME, AUDIO_CONFIG, AUDIO_FRAME = 1, 2, 3, 4
CREATE_NO_WINDOW = 0x08000000
AAC_RATES = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350]
PC_SLOTS = 9          # streams one PC shows at the same time


def local_ips():
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return ips


def _broadcast_targets():
    t = {"255.255.255.255"}
    for ip in local_ips():
        if not ip.startswith("127."):
            t.add(ip.rsplit(".", 1)[0] + ".255")
    return t


def search(timeout=2.0):
    """[{'name','host','port','kind','app','hevc',...}] of receivers on the LAN (MultiCast and StormCast)."""
    found = {}
    mine = local_ips()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.settimeout(0.25)
    end, next_send, sweeps = time.time() + timeout, 0, 0
    try:
        while time.time() < end:
            if time.time() >= next_send:
                targets = _broadcast_targets()
                if sweeps < 2:   # many routers drop broadcasts between devices: ask every address too
                    targets |= {f"{ip.rsplit('.', 1)[0]}.{i}" for ip in mine if not ip.startswith("127.")
                                for i in range(1, 255)}
                    sweeps += 1
                for t in targets:
                    for q, port in ((MC_QUERY, MC_DISCOVERY), (SC_QUERY, SC_DISCOVERY)):
                        try:
                            s.sendto(q, (t, port))
                        except OSError:
                            pass
                next_send = time.time() + 0.6
            try:
                data, addr = s.recvfrom(2048)
            except (socket.timeout, OSError):
                continue
            if addr[0] in mine:
                continue
            try:
                o = json.loads(data.decode("utf-8"))
            except ValueError:
                continue
            o["host"] = addr[0]
            o.setdefault("app", "stormcast" if addr[1] == SC_DISCOVERY else "multicast")
            o.setdefault("port", MC_STREAM if o["app"] == "multicast" else SC_STREAM)
            old = found.get(addr[0])
            if old is None or (old.get("app") != "multicast" and o["app"] == "multicast"):
                found[addr[0]] = o
    finally:
        s.close()
    return list(found.values())


class Responder(threading.Thread):
    """Answers MultiCast searches (and StormCast ones when this PC also listens on the StormCast port)."""

    def __init__(self, name, active_fn, stormcast_too=False):
        super().__init__(daemon=True)
        self.name, self.active_fn, self.stormcast_too = name, active_fn, stormcast_too
        self.socks = []

    def _reply(self, app):
        return json.dumps({"name": self.name, "kind": "pc", "app": app,
                           "port": MC_STREAM if app == "multicast" else SC_STREAM,
                           "maxW": 7680, "maxH": 4320, "hevc": True, "slots": PC_SLOTS,
                           "active": self.active_fn()}).encode()

    def run(self):
        ports = [(MC_DISCOVERY, MC_QUERY, "multicast")]
        if self.stormcast_too:
            ports.append((SC_DISCOVERY, SC_QUERY, "stormcast"))
        for port, q, app in ports:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("0.0.0.0", port))
            except OSError:
                s.close()
                continue
            self.socks.append(s)
            threading.Thread(target=self._serve, args=(s, q, app), daemon=True).start()

    def _serve(self, s, q, app):
        while True:
            try:
                data, addr = s.recvfrom(256)
            except OSError:
                break
            if data.strip() == q:
                try:
                    s.sendto(self._reply(app), addr)
                except OSError:
                    pass

    def stop(self):
        for s in self.socks:
            try:
                s.close()
            except OSError:
                pass


def _read_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return bytes(buf)


def adts_header(asc, frame_len):
    obj = (asc[0] >> 3) & 0x1F
    freq_idx = ((asc[0] & 0x07) << 1) | (asc[1] >> 7)
    chans = (asc[1] >> 3) & 0x0F
    full = frame_len + 7
    return bytes([0xFF, 0xF1, ((obj - 1) & 0x3) << 6 | (freq_idx & 0xF) << 2 | (chans >> 2) & 0x1,
                  (chans & 0x3) << 6 | (full >> 11) & 0x3, (full >> 3) & 0xFF, (full & 0x7) << 5 | 0x1F, 0xFC])


def _nal_starts(au):
    i, n = 0, len(au)
    while True:
        j = au.find(b"\x00\x00\x01", i)
        if j < 0 or j + 3 >= n:
            return
        yield j + 3
        i = j + 3


# --------------------------------------------------------------------------- sending to many screens

class _Target:
    """One receiver: its own socket, queue and drop state."""

    def __init__(self, dev, hello, on_gone):
        self.dev, self.hello, self.on_gone = dev, hello, on_gone
        self.name = dev.get("name", dev["host"])
        self.q = queue.Queue()
        self.video_queued = 0
        self.wait_key = True          # a late joiner starts at the next key frame
        self.lock = threading.Lock()
        self.closed = threading.Event()
        self.sock = None
        self.sent_bytes = 0

    def open(self):
        s = socket.create_connection((self.dev["host"], int(self.dev.get("port", MC_STREAM))), timeout=6)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 << 10)   # queue where frames can still be dropped
        s.settimeout(None)
        s.sendall(MAGIC + struct.pack(">i", len(self.hello)) + self.hello)
        self.sock = s
        threading.Thread(target=self._writer, daemon=True).start()

    def put(self, ptype, blob):
        if self.closed.is_set():
            return
        if ptype == VIDEO_FRAME:
            with self.lock:
                self.video_queued += 1
        self.q.put((ptype, blob))

    def drop_video(self):
        with self.q.mutex:
            kept = [it for it in self.q.queue if it[0] != VIDEO_FRAME]
            self.q.queue.clear()
            self.q.queue.extend(kept)
        with self.lock:
            self.video_queued = 0

    def _writer(self):
        try:
            while not self.closed.is_set():
                try:
                    ptype, blob = self.q.get(timeout=0.3)
                except queue.Empty:
                    continue
                if ptype == VIDEO_FRAME:
                    with self.lock:
                        self.video_queued -= 1
                self.sock.sendall(blob)
                self.sent_bytes += len(blob)
        except OSError:
            pass
        finally:
            if not self.closed.is_set():
                self.close()
                self.on_gone(self)

    def close(self):
        self.closed.set()
        try:
            self.sock and self.sock.close()
        except OSError:
            pass


class FanOutSender:
    """Takes FFmpeg's Annex-B video (stdout) and ADTS audio (local TCP) once and sends it to every receiver."""

    def __init__(self, codec, size, fps, name, on_event):
        self.codec, self.size, self.fps, self.name = codec, size, fps, name
        self.on_event = on_event        # on_event(kind, text): 'joined' / 'left' / 'empty'
        self.targets = []
        self.tlock = threading.Lock()
        self.stopped = threading.Event()
        self.video_cfg = None
        self.audio_cfg = None
        self.stream_id = f"{socket.gethostname()}-{os.getpid()}-{int(time.time() * 1000) % 100000}"
        self.audio_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.audio_srv.bind(("127.0.0.1", 0))
        self.audio_srv.listen(1)
        self.audio_port = self.audio_srv.getsockname()[1]
        self.t0 = time.perf_counter()

    @staticmethod
    def _pkt(ptype, flags, pts, payload):
        return struct.pack(">BBqi", ptype, flags, pts, len(payload)) + payload

    def add_target(self, dev):
        """Connect to one more receiver (can be called while casting). Raises OSError if it can't connect."""
        hello = json.dumps({"name": self.name, "codec": self.codec, "fps": self.fps, "audio": True,
                            "id": self.stream_id, "kind": "pc"}).encode()
        t = _Target(dev, hello, self._gone)
        t.open()
        with self.tlock:
            if self.video_cfg:
                t.put(VIDEO_CONFIG, self.video_cfg)
            if self.audio_cfg:
                t.put(AUDIO_CONFIG, self.audio_cfg)
            self.targets.append(t)
        self.on_event("joined", t.name)
        return t

    def remove_target(self, host):
        with self.tlock:
            gone = [t for t in self.targets if t.dev["host"] == host]
            self.targets = [t for t in self.targets if t.dev["host"] != host]
        for t in gone:
            t.close()
            self.on_event("left", t.name)
        if not self.targets:
            self.on_event("empty", "")

    def _gone(self, t):
        with self.tlock:
            if t in self.targets:
                self.targets.remove(t)
            left = len(self.targets)
        self.on_event("left", t.name)
        if left == 0 and not self.stopped.is_set():
            self.on_event("empty", "")

    def hosts(self):
        with self.tlock:
            return [t.dev["host"] for t in self.targets]

    def names(self):
        with self.tlock:
            return [t.name for t in self.targets]

    def _broadcast(self, ptype, blob, key=False):
        limit = max(4, self.fps // 6)
        with self.tlock:
            targets = list(self.targets)
        for t in targets:
            if ptype == VIDEO_FRAME:
                with t.lock:
                    behind = t.video_queued > limit
                if behind:            # this screen's Wi-Fi can't keep up: skip it to the next key frame
                    t.drop_video()
                    t.wait_key = True
                if t.wait_key and not key:
                    continue
                t.wait_key = False
            t.put(ptype, blob)

    def feed_video(self, stdout):
        """Blocking: split the Annex-B stream into access units on AUD NALs and send them."""
        hevc = self.codec == "hevc"
        aud = b"\x00\x00\x01\x46\x01" if hevc else b"\x00\x00\x01\x09"
        buf = b""
        while not self.stopped.is_set():
            chunk = stdout.read(65536)
            if not chunk:
                break
            buf += chunk
            while True:
                first = buf.find(aud)
                nxt = buf.find(aud, first + 1) if first >= 0 else -1
                if nxt < 0:
                    break
                au, buf = buf[first:nxt], buf[nxt:]
                key, params = False, []
                starts = list(_nal_starts(au))
                for k, st in enumerate(starts):
                    t = (au[st] >> 1) & 0x3F if hevc else au[st] & 0x1F
                    if (hevc and 16 <= t <= 21) or (not hevc and t == 5):
                        key = True
                    if (hevc and t in (32, 33, 34)) or (not hevc and t in (7, 8)):
                        end = starts[k + 1] - 3 if k + 1 < len(starts) else len(au)
                        params.append(b"\x00\x00\x00\x01" + au[st:end].rstrip(b"\x00"))
                if params:
                    cfg = struct.pack(">ii", *self.size) + b"".join(params)
                    if cfg != self.video_cfg:
                        self.video_cfg = cfg
                        self._broadcast(VIDEO_CONFIG, self._pkt(VIDEO_CONFIG, 0, 0, cfg))
                pts = int((time.perf_counter() - self.t0) * 1e6)
                self._broadcast(VIDEO_FRAME, self._pkt(VIDEO_FRAME, 1 if key else 0, pts, au), key)

    def audio_loop(self):
        try:
            self.audio_srv.settimeout(30)
            conn, _ = self.audio_srv.accept()
        except OSError:
            return
        buf = b""
        try:
            while not self.stopped.is_set():
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
                while len(buf) >= 7:
                    if buf[0] != 0xFF or (buf[1] & 0xF0) != 0xF0:
                        i = buf.find(b"\xff", 1)
                        buf = buf[i:] if i > 0 else b""
                        continue
                    flen = ((buf[3] & 0x3) << 11) | (buf[4] << 3) | (buf[5] >> 5)
                    if len(buf) < flen:
                        break
                    hlen = 7 if buf[1] & 0x1 else 9
                    hdr = buf[:7]
                    frame, buf = buf[hlen:flen], buf[flen:]
                    if self.audio_cfg is None:
                        obj = ((hdr[2] >> 6) & 0x3) + 1
                        fi = (hdr[2] >> 2) & 0xF
                        ch = ((hdr[2] & 0x1) << 2) | (hdr[3] >> 6)
                        asc = bytes([(obj << 3) | (fi >> 1), ((fi & 1) << 7) | (ch << 3)])
                        self.audio_cfg = self._pkt(AUDIO_CONFIG, 0, 0, struct.pack(">ii", AAC_RATES[fi], ch) + asc)
                        self._broadcast(AUDIO_CONFIG, self.audio_cfg)
                    pts = int((time.perf_counter() - self.t0) * 1e6)
                    self._broadcast(AUDIO_FRAME, self._pkt(AUDIO_FRAME, 0, pts, frame))
        except OSError:
            pass

    def stop(self):
        self.stopped.set()
        with self.tlock:
            targets, self.targets = self.targets, []
        for t in targets:
            t.close()
        try:
            self.audio_srv.close()
        except OSError:
            pass


# --------------------------------------------------------------------------- receiving many screens

class _Incoming:
    """One sender shown on this PC."""
    _ids = itertools.count(1)

    def __init__(self, conn, addr):
        self.conn, self.addr = conn, addr
        self.num = next(self._ids)
        self.name = addr[0]
        self.fmt = "h264"
        self.w = self.h = 0
        self.vproc = None
        self.aproc = None
        self.asc = None
        self.hwnd = None
        self.title = ""
        self.closed = False
        self.stream_id = ""
        self.kind = ""
        self.ctrl = None         # remote.ControlClient while this PC controls that sender


class GridReceiver:
    """Shows every phone / PC that casts to this PC, each in its own borderless window.

    layout: 'grid'   all senders side by side on one monitor
            'spread' sender 1 on monitor 1, sender 2 on monitor 2, ...
            'solo'   one chosen sender full screen on the chosen monitor (the others keep running behind it)
    Sound plays from one sender at a time (the 'audio' one)."""

    def __init__(self, ffplay, name, on_change, stormcast_too=True):
        self.ffplay, self.name, self.on_change = ffplay, name, on_change
        self.stormcast_too = stormcast_too
        self.servers = []
        self.responder = None
        self.sessions = []
        self.lock = threading.RLock()
        self.running = False
        self.layout, self.monitor, self.on_top = "grid", 0, False
        self.audio_num = None          # which sender's sound plays
        self.solo_num = None
        self.forwarder = None          # remote.InputForwarder, while controlling any sender
        self.on_pause = None

    # ------------------------------------------------------------ control
    def start(self):
        self.running = True
        ports = [MC_STREAM] + ([SC_STREAM] if self.stormcast_too else [])
        bound = []
        for port in ports:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                srv.bind(("0.0.0.0", port))
            except OSError:
                srv.close()
                if port == MC_STREAM:
                    raise
                continue
            srv.listen(8)
            self.servers.append(srv)
            bound.append(port)
            threading.Thread(target=self._accept, args=(srv,), daemon=True).start()
        self.responder = Responder(self.name, self.count, stormcast_too=SC_STREAM in bound)
        self.responder.start()
        threading.Thread(target=self._keep_placed, daemon=True).start()

    def stop(self):
        self.running = False
        if self.forwarder:
            self.forwarder.stop()
            self.forwarder = None
        if self.responder:
            self.responder.stop()
        for s in self.servers:
            try:
                s.close()
            except OSError:
                pass
        with self.lock:
            sessions = list(self.sessions)
        for ses in sessions:
            self._close(ses)

    def count(self):
        with self.lock:
            return len(self.sessions)

    def list(self):
        with self.lock:
            return [dict(num=s.num, name=s.name, w=s.w, h=s.h, codec=s.fmt, audio=s.num == self.audio_num,
                         solo=s.num == self.solo_num, can_control=s.kind == "pc" and bool(s.stream_id),
                         control=bool(s.ctrl and not s.ctrl.closed.is_set())) for s in self.sessions]

    # ------------------------------------------------------------ remote control (this PC's mouse/keyboard -> sender)
    def control(self, num, code):
        """Starts controlling a casting PC. Raises PermissionError / OSError with a readable reason."""
        import remote
        with self.lock:
            ses = next((s for s in self.sessions if s.num == num), None)
        if not ses:
            raise OSError("That screen is no longer showing.")
        client = remote.ControlClient(ses.addr[0], ses.stream_id, code, self.name,
                                      on_closed=lambda: threading.Thread(target=self._control_ended, daemon=True).start())
        old, ses.ctrl = ses.ctrl, client
        if old:
            old.close()
        if not self.forwarder:
            self.forwarder = remote.InputForwarder(self._control_targets, self.on_pause)
            self.forwarder.start()
        self.forwarder.paused = False
        self.on_change()

    def release_control(self, num):
        with self.lock:
            ses = next((s for s in self.sessions if s.num == num), None)
        if ses and ses.ctrl:
            ses.ctrl.close()
            ses.ctrl = None
        self._maybe_stop_forwarder()
        self.on_change()

    def _control_ended(self):
        self._maybe_stop_forwarder()
        self.on_change()

    def _control_targets(self):
        # called from the input hook: no locks, just a snapshot
        return [(s.hwnd, s.w, s.h, s.ctrl) for s in list(self.sessions) if s.ctrl and s.hwnd]

    def _maybe_stop_forwarder(self):
        if self.forwarder and not any(s.ctrl and not s.ctrl.closed.is_set() for s in list(self.sessions)):
            self.forwarder.stop()
            self.forwarder = None

    def set_layout(self, layout, monitor, on_top=False):
        with self.lock:
            self.layout, self.monitor, self.on_top = layout, monitor, on_top
            if layout != "solo":
                self.solo_num = None
        self.arrange()

    def set_solo(self, num):
        with self.lock:
            self.solo_num = num
            if num is not None:
                self.layout = "solo"
            elif self.layout == "solo":
                self.layout = "grid"
        self.arrange()
        self.on_change()

    def set_audio(self, num):
        with self.lock:
            if self.audio_num == num:
                return
            old = next((s for s in self.sessions if s.num == self.audio_num), None)
            new = next((s for s in self.sessions if s.num == num), None)
            self.audio_num = num
            if old:
                self._stop_audio(old)
            if new and new.asc:
                self._start_audio(new)
        self.on_change()

    def disconnect(self, num):
        with self.lock:
            ses = next((s for s in self.sessions if s.num == num), None)
        if ses:
            self._close(ses)

    # ------------------------------------------------------------ windows
    def _rects(self):
        mons = winmon.monitors() or [dict(x=0, y=0, w=1920, h=1080)]
        mon = mons[self.monitor] if self.monitor < len(mons) else mons[0]
        with self.lock:
            sessions = [s for s in self.sessions if s.vproc]
        if not sessions:
            return {}
        if self.layout == "spread":
            return {s.num: (mons[i % len(mons)]["x"], mons[i % len(mons)]["y"], mons[i % len(mons)]["w"],
                            mons[i % len(mons)]["h"]) for i, s in enumerate(sessions)}
        if self.layout == "solo" and self.solo_num is not None:
            full = (mon["x"], mon["y"], mon["w"], mon["h"])
            return {s.num: full for s in sessions}
        cells = winmon.grid_cells(len(sessions), mon["x"], mon["y"], mon["w"], mon["h"])
        return {s.num: cells[i] for i, s in enumerate(sessions)}

    def arrange(self):
        rects = self._rects()
        with self.lock:
            sessions = list(self.sessions)
        solo = self.solo_num if self.layout == "solo" else None
        # the solo window goes last, so it ends up on top
        for s in sorted(sessions, key=lambda x: x.num == solo):
            if not s.hwnd:
                s.hwnd = winmon.find_window(s.title)
            if s.hwnd and s.num in rects:
                winmon.place(s.hwnd, *rects[s.num], topmost=self.on_top or s.num == solo)

    def _keep_placed(self):
        """ffplay windows appear a moment after they start: place them as soon as they exist."""
        while self.running:
            time.sleep(0.4)
            with self.lock:
                pending = [s for s in self.sessions if s.vproc and not s.hwnd]
            if pending:
                self.arrange()

    # ------------------------------------------------------------ processes
    def _ffplay(self, args, title=None):
        cmd = [self.ffplay, "-hide_banner", "-loglevel", "error", "-fflags", "nobuffer", "-flags", "low_delay",
               "-probesize", "32", "-analyzeduration", "0"] + args
        if title:
            cmd += ["-window_title", title]
        cmd += ["-i", "pipe:0"]
        env = dict(os.environ, SDL_WINDOWS_DPI_AWARENESS="permonitorv2")   # sharp video on high-DPI screens
        return subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                bufsize=0, creationflags=CREATE_NO_WINDOW, env=env)

    def _start_video(self, ses, data):
        if ses.vproc:
            ses.vproc.kill()
        ses.hwnd = None
        ses.title = f"{ses.name} · MultiCast #{ses.num}"
        rect = self._rects().get(ses.num) or (100, 100, 960, 540)
        args = ["-noborder", "-left", str(int(rect[0])), "-top", str(int(rect[1])), "-x", str(int(rect[2])),
                "-y", str(int(rect[3])), "-framedrop", "-use_wallclock_as_timestamps", "1", "-f", ses.fmt]
        if self.on_top:
            args = ["-alwaysontop"] + args
        ses.vproc = self._ffplay(args, ses.title)
        ses.vproc.stdin.write(data)

    def _start_audio(self, ses):
        self._stop_audio(ses)
        ses.aproc = self._ffplay(["-nodisp", "-f", "aac"])

    @staticmethod
    def _stop_audio(ses):
        if ses.aproc:
            try:
                ses.aproc.kill()
            except OSError:
                pass
            ses.aproc = None

    def _close(self, ses):
        if ses.closed:
            return
        ses.closed = True
        if ses.ctrl:
            ses.ctrl.close()
            ses.ctrl = None
        for p in (ses.vproc, ses.aproc):
            if p:
                try:
                    p.kill()
                except OSError:
                    pass
        try:
            ses.conn.close()
        except OSError:
            pass
        with self.lock:
            if ses in self.sessions:
                self.sessions.remove(ses)
            if self.solo_num == ses.num:
                self.solo_num = None
                if self.layout == "solo":
                    self.layout = "grid"
            if self.audio_num == ses.num:     # give the sound to the next sender
                self.audio_num = None
                nxt = next((s for s in self.sessions if s.asc), None)
                if nxt:
                    self.audio_num = nxt.num
                    self._start_audio(nxt)
        self._maybe_stop_forwarder()
        self.arrange()
        self.on_change()

    def _accept(self, srv):
        while self.running:
            try:
                conn, addr = srv.accept()
            except OSError:
                break
            with self.lock:
                full = len(self.sessions) >= PC_SLOTS
            if full:
                conn.close()
                continue
            threading.Thread(target=self._session, args=(conn, addr), daemon=True).start()

    def _session(self, conn, addr):
        ses = _Incoming(conn, addr)
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
            if _read_exact(conn, 4) != MAGIC:
                return
            (n,) = struct.unpack(">i", _read_exact(conn, 4))
            hdr = json.loads(_read_exact(conn, n).decode("utf-8"))
            ses.name = hdr.get("name", addr[0])
            ses.fmt = "hevc" if hdr.get("codec") == "hevc" else "h264"
            ses.stream_id, ses.kind = str(hdr.get("id", "")), str(hdr.get("kind", ""))
            with self.lock:
                self.sessions.append(ses)
                if self.audio_num is None:
                    self.audio_num = ses.num
            self.on_change()
            while self.running and not ses.closed:
                ptype, flags, pts, ln = struct.unpack(">BBqi", _read_exact(conn, 14))
                data = _read_exact(conn, ln)
                if ptype == VIDEO_CONFIG:
                    ses.w, ses.h = struct.unpack(">ii", data[:8])
                    self._start_video(ses, data[8:])
                    self.on_change()
                    self.arrange()
                elif ptype == VIDEO_FRAME and ses.vproc:
                    if ses.vproc.poll() is not None:
                        break                      # the window was closed
                    ses.vproc.stdin.write(data)
                elif ptype == AUDIO_CONFIG:
                    ses.asc = data[8:]
                    if self.audio_num == ses.num:
                        self._start_audio(ses)
                elif ptype == AUDIO_FRAME and ses.aproc and ses.asc:
                    try:
                        ses.aproc.stdin.write(adts_header(ses.asc, len(data)) + data)
                    except OSError:
                        ses.aproc = None
        except (OSError, ConnectionError, ValueError, struct.error):
            pass
        finally:
            self._close(ses)
