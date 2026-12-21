"""
MultiCast remote control (PC -> PC): use the receiving PC's mouse and keyboard on the PC that is casting.

Off by default. The casting PC turns it on per cast ("Allow control"), which shows a 6-digit code. The receiving PC
clicks "Control" on that screen and types the code. Only PCs that are receiving that cast can connect, and the
casting PC can turn it off at any time (held keys and buttons are released).

TCP port 47812 on the casting PC:
  receiver -> sender: "MCI1" | int32 len | json {"id": stream id, "code": "123456", "name": "..."}
  sender -> receiver: int32 len | json {"ok": true} or {"ok": false, "why": "..."}
  then receiver -> sender events, each 8 bytes: u8 kind | 7 bytes payload
    1 MOVE    u16 x, u16 y  (0..65535 across the shared screen)
    2 BUTTON  u8 button (1 left, 2 right, 3 middle, 4 x1, 5 x2), u8 down
    3 WHEEL   i16 delta, u8 horizontal
    4 KEY     u16 virtual key, u16 scan code, u8 flags (1 = up, 2 = extended)
    5 PING    (keeps the connection alive)
"""
import ctypes
import json
import queue
import random
import socket
import struct
import threading
import time
from ctypes import wintypes

import winmon  # noqa: F401  (sets per-monitor DPI awareness, so coordinates are real pixels)

PORT = 47812
MAGIC = b"MCI1"
MOVE, BUTTON, WHEEL, KEY, PING = 1, 2, 3, 4, 5

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# ----------------------------------------------------------------------------- SendInput (casting PC)
ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT

MOUSEEVENTF_MOVE, MOUSEEVENTF_ABSOLUTE, MOUSEEVENTF_VIRTUALDESK = 0x0001, 0x8000, 0x4000
MOUSEEVENTF_WHEEL, MOUSEEVENTF_HWHEEL = 0x0800, 0x1000
BUTTON_FLAGS = {1: (0x0002, 0x0004, 0), 2: (0x0008, 0x0010, 0), 3: (0x0020, 0x0040, 0),
                4: (0x0080, 0x0100, 1), 5: (0x0080, 0x0100, 2)}       # (down, up, xbutton data)
KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP = 0x0001, 0x0002
INJECT_TAG = 0x4D43494E   # "MCIN": marks input MultiCast injected, so our own hook never forwards it back


def _send(*inputs):
    arr = (INPUT * len(inputs))(*inputs)
    user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))


def _mouse(flags, dx=0, dy=0, data=0):
    i = INPUT(type=0)
    i.u.mi = MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, INJECT_TAG)
    return i


def _key(vk, scan, flags):
    i = INPUT(type=1)
    i.u.ki = KEYBDINPUT(vk, scan, flags, 0, INJECT_TAG)
    return i


def _virtual_screen():
    g = user32.GetSystemMetrics
    return g(76), g(77), max(1, g(78)), max(1, g(79))   # SM_X/Y/CX/CYVIRTUALSCREEN


def monitor_rect(src):
    """Desktop rectangle (x, y, w, h) of the captured screen. src = (index, width, height) from probe_monitors."""
    mons = winmon.monitors()
    idx, w, h = src
    if idx < len(mons) and (mons[idx]["w"], mons[idx]["h"]) == (w, h):
        m = mons[idx]
    else:
        same = [m for m in mons if (m["w"], m["h"]) == (w, h)]
        m = same[0] if same else (mons[idx] if idx < len(mons) else (mons[0] if mons else dict(x=0, y=0, w=w, h=h)))
    return m["x"], m["y"], m["w"], m["h"]


class _Grant:
    """Control allowed for one cast."""

    def __init__(self, stream_id, code, rect, hosts_fn, on_event):
        self.stream_id, self.code, self.rect, self.hosts_fn, self.on_event = stream_id, code, rect, hosts_fn, on_event
        self.conns = {}          # socket -> name of the PC controlling
        self.lock = threading.Lock()


class ControlServer:
    """One per app, on the casting PC. Jobs allow / revoke control; receivers connect with the code."""

    def __init__(self):
        self.grants = {}
        self.lock = threading.Lock()
        self.srv = None

    def allow(self, stream_id, rect, hosts_fn, on_event):
        """Turns control on for a cast. Returns the 6-digit code. Raises OSError if the port is taken."""
        self._listen()
        code = f"{random.SystemRandom().randrange(0, 1000000):06d}"
        with self.lock:
            self.grants[stream_id] = _Grant(stream_id, code, rect, hosts_fn, on_event)
        return code

    def revoke(self, stream_id):
        with self.lock:
            g = self.grants.pop(stream_id, None)
        if g:
            with g.lock:
                conns = list(g.conns)
            for c in conns:
                try:
                    c.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                c.close()

    def controllers(self, stream_id):
        with self.lock:
            g = self.grants.get(stream_id)
        if not g:
            return []
        with g.lock:
            return list(g.conns.values())

    def _listen(self):
        if self.srv:
            return
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("0.0.0.0", PORT))
        s.listen(4)
        self.srv = s
        threading.Thread(target=self._accept, daemon=True).start()

    def stop(self):
        for sid in list(self.grants):
            self.revoke(sid)
        if self.srv:
            self.srv.close()
            self.srv = None

    def _accept(self):
        while self.srv:
            try:
                conn, addr = self.srv.accept()
            except OSError:
                break
            threading.Thread(target=self._client, args=(conn, addr), daemon=True).start()

    @staticmethod
    def _reply(conn, obj):
        b = json.dumps(obj).encode()
        conn.sendall(struct.pack(">i", len(b)) + b)

    def _client(self, conn, addr):
        held_keys, held_buttons = {}, set()
        g = None
        try:
            conn.settimeout(10)
            if _read_exact(conn, 4) != MAGIC:
                return
            (n,) = struct.unpack(">i", _read_exact(conn, 4))
            if not 0 < n < 4096:
                return
            hello = json.loads(_read_exact(conn, n).decode("utf-8"))
            with self.lock:
                g = self.grants.get(hello.get("id"))
            if not g:
                self._reply(conn, {"ok": False, "why": "Control is switched off on that PC. Ask its user to press "
                                                      "\"Allow control\" on this cast."})
                return
            if addr[0] not in g.hosts_fn():
                self._reply(conn, {"ok": False, "why": "Only screens that are receiving this cast can control it."})
                return
            if str(hello.get("code", "")).strip() != g.code:
                time.sleep(1.0)               # slows down guessing
                self._reply(conn, {"ok": False, "why": "Wrong code."})
                return
            who = str(hello.get("name") or addr[0])[:60]
            with g.lock:
                g.conns[conn] = who
            self._reply(conn, {"ok": True})
            g.on_event("control", f"{who} is now controlling this PC.")
            conn.settimeout(30)
            x0, y0, w, h = g.rect
            vx, vy, vw, vh = _virtual_screen()
            while True:
                ev = _read_exact(conn, 8)
                kind = ev[0]
                if kind == MOVE:
                    x, y = struct.unpack(">HH", ev[1:5])
                    px = x0 + x * (w - 1) / 65535.0
                    py = y0 + y * (h - 1) / 65535.0
                    nx = int(round((px - vx) * 65535.0 / max(1, vw - 1)))
                    ny = int(round((py - vy) * 65535.0 / max(1, vh - 1)))
                    _send(_mouse(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, nx, ny))
                elif kind == BUTTON:
                    b, down = ev[1], ev[2]
                    if b in BUTTON_FLAGS:
                        f_down, f_up, data = BUTTON_FLAGS[b]
                        _send(_mouse(f_down if down else f_up, data=data))
                        (held_buttons.add if down else held_buttons.discard)(b)
                elif kind == WHEEL:
                    (delta,) = struct.unpack(">h", ev[1:3])
                    _send(_mouse(MOUSEEVENTF_HWHEEL if ev[3] else MOUSEEVENTF_WHEEL, data=delta))
                elif kind == KEY:
                    vk, scan = struct.unpack(">HH", ev[1:5])
                    fl = ev[5]
                    flags = (KEYEVENTF_KEYUP if fl & 1 else 0) | (KEYEVENTF_EXTENDEDKEY if fl & 2 else 0)
                    _send(_key(vk, scan, flags))
                    if fl & 1:
                        held_keys.pop(vk, None)
                    else:
                        held_keys[vk] = (scan, fl & 2)
        except Exception:  # noqa: BLE001  (a bad or closed connection just ends control)
            pass
        finally:
            # never leave a key or button stuck down on this PC
            for vk, (scan, ext) in held_keys.items():
                _send(_key(vk, scan, KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if ext else 0)))
            for b in held_buttons:
                _send(_mouse(BUTTON_FLAGS[b][1], data=BUTTON_FLAGS[b][2]))
            if g:
                with g.lock:
                    who = g.conns.pop(conn, None)
                if who:
                    g.on_event("control", f"{who} stopped controlling this PC.")
            try:
                conn.close()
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


# ----------------------------------------------------------------------------- receiving PC
class ControlClient:
    """Connection from the receiving PC to one casting PC."""

    def __init__(self, host, stream_id, code, name, on_closed=None):
        self.on_closed = on_closed
        self.q = queue.Queue()
        self.closed = threading.Event()
        s = socket.create_connection((host, PORT), timeout=6)
        try:
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            hello = json.dumps({"id": stream_id, "code": code, "name": name}).encode()
            s.sendall(MAGIC + struct.pack(">i", len(hello)) + hello)
            (n,) = struct.unpack(">i", _read_exact(s, 4))
            reply = json.loads(_read_exact(s, n).decode("utf-8"))
        except Exception:
            s.close()
            raise
        if not reply.get("ok"):
            s.close()
            raise PermissionError(reply.get("why", "Refused."))
        s.settimeout(None)
        self.sock = s
        threading.Thread(target=self._writer, daemon=True).start()
        threading.Thread(target=self._watch, daemon=True).start()

    def _watch(self):
        """The casting PC never sends after the handshake: anything here means it closed (Block control / stop)."""
        try:
            while not self.closed.is_set() and self.sock.recv(64):
                pass
        except OSError:
            pass
        self.close()

    def send(self, kind, payload=b""):
        if not self.closed.is_set():
            self.q.put(bytes([kind]) + payload.ljust(7, b"\0"))

    def _writer(self):
        last_ping = time.time()
        try:
            while not self.closed.is_set():
                try:
                    ev = self.q.get(timeout=5)
                except queue.Empty:
                    ev = None
                batch = [ev] if ev else []
                while True:
                    try:
                        batch.append(self.q.get_nowait())
                    except queue.Empty:
                        break
                # only the newest of several queued mouse moves matters
                out, pending_move = [], None
                for e in batch:
                    if e[0] == MOVE:
                        pending_move = e
                        continue
                    if pending_move:
                        out.append(pending_move)
                        pending_move = None
                    out.append(e)
                if pending_move:
                    out.append(pending_move)
                if not out and time.time() - last_ping > 10:
                    out.append(bytes([PING]) + b"\0" * 7)
                if out:
                    self.sock.sendall(b"".join(out))
                    last_ping = time.time()
        except OSError:
            pass
        self.close()

    def close(self):
        if self.closed.is_set():
            return
        self.closed.set()
        try:
            self.sock.close()
        except OSError:
            pass
        if self.on_closed:
            try:
                self.on_closed()
            except Exception:  # noqa: BLE001
                pass


# low-level hooks
LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.WindowFromPoint.argtypes = [wintypes.POINT]
user32.WindowFromPoint.restype = wintypes.HWND
user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND
user32.GetAsyncKeyState.restype = ctypes.c_short
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP, WM_RBUTTONDOWN, WM_RBUTTONUP = 0x200, 0x201, 0x202, 0x204, 0x205
WM_MBUTTONDOWN, WM_MBUTTONUP, WM_MOUSEWHEEL, WM_XBUTTONDOWN, WM_XBUTTONUP, WM_MOUSEHWHEEL = (
    0x207, 0x208, 0x20A, 0x20B, 0x20C, 0x20E)
WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x100, 0x101, 0x104, 0x105
VK_END, VK_CONTROL, VK_MENU = 0x23, 0x11, 0x12
MOUSE_BUTTONS = {WM_LBUTTONDOWN: (1, 1), WM_LBUTTONUP: (1, 0), WM_RBUTTONDOWN: (2, 1), WM_RBUTTONUP: (2, 0),
                 WM_MBUTTONDOWN: (3, 1), WM_MBUTTONUP: (3, 0)}


class InputForwarder:
    """On the receiving PC: while a controlled video window is in front, its mouse and keyboard go to that PC.

    targets_fn() -> [(hwnd, video_w, video_h, ControlClient)]. Ctrl+Alt+End pauses / resumes forwarding.
    Clicking a window that isn't in front just brings it to the front (that click is not sent)."""

    def __init__(self, targets_fn, on_pause=None):
        self.targets_fn, self.on_pause = targets_fn, on_pause
        self.paused = False
        self.tid = None
        self.thread = None
        self._mproc = HOOKPROC(self._mouse_hook)
        self._kproc = HOOKPROC(self._key_hook)
        self._down_inside = set()   # buttons pressed while forwarding (their "up" goes to the same PC)
        self._keys_sent = {}        # vk -> client, so key-ups follow their key-downs
        self._cache = ([], 0.0)

    def start(self):
        if self.thread:
            return
        ready = threading.Event()
        self.thread = threading.Thread(target=self._loop, args=(ready,), daemon=True)
        self.thread.start()
        ready.wait(3)

    def stop(self):
        if self.tid:
            user32.PostThreadMessageW(self.tid, 0x0012, 0, 0)   # WM_QUIT
        self.thread = None
        self.tid = None

    def _loop(self, ready):
        self.tid = kernel32.GetCurrentThreadId()
        mod = kernel32.GetModuleHandleW(None)
        hm = user32.SetWindowsHookExW(14, self._mproc, mod, 0)   # WH_MOUSE_LL
        hk = user32.SetWindowsHookExW(13, self._kproc, mod, 0)   # WH_KEYBOARD_LL
        ready.set()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        if hm:
            user32.UnhookWindowsHookEx(hm)
        if hk:
            user32.UnhookWindowsHookEx(hk)

    def _targets(self):
        lst, t = self._cache
        if time.time() - t > 0.25:     # hooks must answer fast: refresh the window list a few times a second
            lst = [x for x in self.targets_fn() if x[0] and not x[3].closed.is_set()]
            self._cache = (lst, time.time())
        return lst

    @staticmethod
    def _video_rect(hwnd, vw, vh):
        r = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
            return None
        ww, wh = r.right - r.left, r.bottom - r.top
        if ww <= 0 or wh <= 0:
            return None
        if vw <= 0 or vh <= 0:
            return r.left, r.top, ww, wh
        s = min(ww / vw, wh / vh)                 # ffplay keeps the shape and centres the video
        dw, dh = vw * s, vh * s
        return r.left + (ww - dw) / 2, r.top + (wh - dh) / 2, dw, dh

    def _under(self, pt):
        top = user32.GetAncestor(user32.WindowFromPoint(pt), 2)   # GA_ROOT
        for hwnd, vw, vh, client in self._targets():
            if hwnd == top:
                return hwnd, vw, vh, client
        return None

    def _mouse_hook(self, code, wparam, lparam):
        try:
            if code == 0 and not self.paused:
                m = ctypes.cast(lparam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                if not (m.flags & 1) and m.dwExtraInfo != INJECT_TAG:     # ignore injected input
                    if self._handle_mouse(wparam, m):
                        return 1
        except Exception:  # noqa: BLE001  (a hook must never raise)
            pass
        return user32.CallNextHookEx(None, code, wparam, lparam)

    def _handle_mouse(self, msg, m):
        hit = self._under(m.pt)
        if not hit:
            # a button pressed inside and released outside still has to be released over there
            if msg in (WM_LBUTTONUP, WM_RBUTTONUP, WM_MBUTTONUP) and self._down_inside:
                b = MOUSE_BUTTONS[msg][0]
                for client in list(self._targets()):
                    if (b, client[3]) in self._down_inside:
                        client[3].send(BUTTON, bytes([b, 0]))
                        self._down_inside.discard((b, client[3]))
            return False
        hwnd, vw, vh, client = hit
        if user32.GetForegroundWindow() != hwnd:
            return False                        # first click only brings the window to the front
        rect = self._video_rect(hwnd, vw, vh)
        if not rect:
            return False
        x, y, w, h = rect
        fx = min(1.0, max(0.0, (m.pt.x - x) / max(1.0, w)))
        fy = min(1.0, max(0.0, (m.pt.y - y) / max(1.0, h)))
        pos = struct.pack(">HH", int(fx * 65535), int(fy * 65535))
        if msg == WM_MOUSEMOVE:
            client.send(MOVE, pos)
            return False                         # the local pointer keeps moving too
        client.send(MOVE, pos)
        if msg in MOUSE_BUTTONS:
            b, down = MOUSE_BUTTONS[msg]
            client.send(BUTTON, bytes([b, down]))
            (self._down_inside.add if down else self._down_inside.discard)((b, client))
            return True
        if msg in (WM_XBUTTONDOWN, WM_XBUTTONUP):
            b = 4 if (m.mouseData >> 16) == 1 else 5
            client.send(BUTTON, bytes([b, 1 if msg == WM_XBUTTONDOWN else 0]))
            return True
        if msg in (WM_MOUSEWHEEL, WM_MOUSEHWHEEL):
            delta = ctypes.c_short(m.mouseData >> 16).value
            client.send(WHEEL, struct.pack(">hB", delta, 1 if msg == WM_MOUSEHWHEEL else 0))
            return True
        return False

    def _key_hook(self, code, wparam, lparam):
        try:
            if code == 0:
                k = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if not (k.flags & 0x10) and k.dwExtraInfo != INJECT_TAG:     # LLKHF_INJECTED
                    if self._handle_key(wparam, k):
                        return 1
        except Exception:  # noqa: BLE001
            pass
        return user32.CallNextHookEx(None, code, wparam, lparam)

    def _handle_key(self, msg, k):
        up = msg in (WM_KEYUP, WM_SYSKEYUP)
        vk = k.vkCode
        # Ctrl+Alt+End: pause / resume (never sent)
        if vk == VK_END and not up and user32.GetAsyncKeyState(VK_CONTROL) & 0x8000 \
                and user32.GetAsyncKeyState(VK_MENU) & 0x8000:
            self.paused = not self.paused
            self._release_keys()
            if self.on_pause:
                self.on_pause(self.paused)
            return True
        if up and vk in self._keys_sent:          # finish keys that went over there, even if focus moved
            client = self._keys_sent.pop(vk)
            client.send(KEY, struct.pack(">HHB", vk, k.scanCode, 1 | (2 if k.flags & 1 else 0)))
            return True
        if self.paused or up:
            return False
        fg = user32.GetForegroundWindow()
        hit = next((t for t in self._targets() if t[0] == fg), None)
        if not hit:
            return False
        client = hit[3]
        client.send(KEY, struct.pack(">HHB", vk, k.scanCode, 2 if k.flags & 1 else 0))
        self._keys_sent[vk] = client
        return True

    def _release_keys(self):
        for vk, client in list(self._keys_sent.items()):
            client.send(KEY, struct.pack(">HHB", vk, 0, 1))
        self._keys_sent.clear()
