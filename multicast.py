"""
MultiCast - connect many screens over Wi-Fi: send this PC's screen to several TVs / phones / PCs at once,
show several phones / PCs on this PC in a grid or across its monitors, and use other devices as extra monitors.
Up to 4K HDR, with sound. Works with the MultiCast Android app (phones + Android TV), StormCast and Google Cast.
"""
import ctypes
import json
import os
import queue
import socket
import sys
import threading
import time
import tkinter as tk
import webbrowser
from tkinter import messagebox, simpledialog, ttk

import netcast
import remote
import winmon
import winmute
from pipeline import (APP_DIR, CUSTOM, LOG_FILE, PRESETS, RESOLUTIONS, CODECS, LATENCY, AUDIO_BITRATES, DEFAULTS,
                      SETTINGS_FILE, CastJob, find_ffmpeg, log, pick_encoder, probe_encoders, probe_monitors,
                      windows_hdr_states)

VDD_URL = "https://github.com/VirtualDrivers/Virtual-Display-Driver"
C = dict(bg="#0A0F1F", card="#141A33", card2="#1D2550", field="#232C5A", border="#2E3A74", fg="#EEF2FF",
         muted="#9AA4D4", yellow="#FFD60A", orange="#FB923C", pink="#F472B6", purple="#A78BFA",
         cyan="#22D3EE", green="#34D399", red="#F87171", blue="#60A5FA")
ICONS = {"tv": "📺", "pc": "💻", "phone": "📱", "cast": "📡"}


def _shade(hex_color, f):
    r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    if f > 0:
        r, g, b = (int(v + (255 - v) * f) for v in (r, g, b))
    else:
        r, g, b = (int(v * (1 + f)) for v in (r, g, b))
    return "#%02x%02x%02x" % (r, g, b)


class Btn(tk.Label):
    """Flat coloured button with hover; turns red while its text starts with 'Stop' or '■'."""

    def __init__(self, parent, text, color, command, small=False):
        self.base, self.command = color, command
        self.enabled, self.hover = True, False
        font = ("Segoe UI Black", 14) if not small else ("Segoe UI Semibold", 10)
        super().__init__(parent, text=text, font=font, cursor="hand2", padx=12 if small else 18, pady=4 if small else 12)
        self.bind("<Enter>", lambda e: self._set_hover(True))
        self.bind("<Leave>", lambda e: self._set_hover(False))
        self.bind("<Button-1>", lambda e: self.enabled and self.command())
        self._paint()

    def _set_hover(self, on):
        self.hover = on
        self._paint()

    def _paint(self):
        t = str(self.cget("text"))
        col = C["red"] if t.startswith(("Stop", "■")) else self.base
        if not self.enabled:
            col = C["border"]
        super().configure(bg=_shade(col, 0.25) if self.hover and self.enabled else col,
                          fg=C["bg"] if self.enabled else C["muted"])

    def configure(self, cnf=None, **kw):
        if "state" in kw:
            self.enabled = kw.pop("state") != "disabled"
        res = super().configure(cnf, **kw)
        self._paint()
        return res

    config = configure


class Chip(tk.Frame):
    """Clickable card: title + details, filled with its colour when chosen."""

    def __init__(self, parent, app, title, detail, color, on_click):
        super().__init__(parent, cursor="hand2", highlightthickness=2)
        self.color, self.on_click = color, on_click
        self.t = tk.Label(self, text=title, font=("Segoe UI Semibold", 10), anchor="w")
        self.d = tk.Label(self, text=detail, font=("Segoe UI", 8), anchor="w", justify="left", wraplength=app.px(130))
        self.t.pack(fill="x", padx=app.px(8), pady=(app.px(5), 0))
        self.d.pack(fill="x", padx=app.px(8), pady=(0, app.px(6)))
        for w in (self, self.t, self.d):
            w.bind("<Button-1>", lambda e: self.on_click())
        self.paint(False)

    def paint(self, on):
        bg = self.color if on else C["card2"]
        self.configure(bg=bg, highlightbackground=self.color if on else C["border"], highlightcolor=self.color)
        self.t.configure(bg=bg, fg=C["bg"] if on else self.color)
        self.d.configure(bg=bg, fg=C["bg"] if on else C["muted"])


class DeviceRow(tk.Frame):
    """One screen in the list: tick box, icon, name and how it connects. Click anywhere to choose it."""

    def __init__(self, parent, app, key, dev):
        super().__init__(parent, bg=C["card2"], cursor="hand2", highlightthickness=2, highlightbackground=C["border"])
        self.app, self.key, self.dev = app, key, dev
        px = app.px
        self.box = tk.Canvas(self, width=px(22), height=px(22), bg=C["card2"], highlightthickness=0)
        self.box.pack(side="left", padx=(px(10), px(8)), pady=px(8))
        self.icon = tk.Label(self, text=ICONS.get(dev["kind"], "📺"), bg=C["card2"], fg=C["fg"], font=("Segoe UI Emoji", 14))
        self.icon.pack(side="left")
        txt = tk.Frame(self, bg=C["card2"])
        txt.pack(side="left", fill="x", expand=True, padx=(px(8), px(8)), pady=px(5))
        self.name = tk.Label(txt, text=dev["name"], bg=C["card2"], fg=C["fg"], font=("Segoe UI Semibold", 10), anchor="w")
        self.name.pack(fill="x")
        self.sub = tk.Label(txt, text=dev["sub"], bg=C["card2"], fg=C["muted"], font=("Segoe UI", 8), anchor="w")
        self.sub.pack(fill="x")
        self.parts = (self, self.box, self.icon, txt, self.name, self.sub)
        for w in self.parts:
            w.bind("<Button-1>", lambda e: app.toggle_device(self.key))
        self.paint()

    def paint(self):
        on = self.key in self.app.selected
        px = self.app.px
        col = C["cyan"] if on else C["border"]
        self.configure(highlightbackground=col)
        self.box.delete("all")
        self.box.create_rectangle(px(2), px(2), px(20), px(20), outline=col, width=px(2), fill=C["cyan"] if on else C["field"])
        if on:
            self.box.create_line(px(6), px(11), px(10), px(15), px(17), px(6), fill=C["bg"], width=px(3))


class App:
    def __init__(self, root):
        self.root = root
        self.q = queue.Queue()
        self.cfg = dict(DEFAULTS, selected=[], rx_layout="grid", rx_monitor=0, rx_top=False)
        try:
            with open(SETTINGS_FILE, encoding="utf-8") as f:
                self.cfg.update(json.load(f))
        except (OSError, ValueError):
            pass
        self.ffmpeg = find_ffmpeg()
        self.encoders, self.monitors, self.winmons = {}, [], winmon.monitors()
        self.devices = {}                  # key -> {'name','sub','kind','type':'direct'|'cast','obj'}
        self.selected = set(self.cfg.get("selected", []))
        self.jobs = {}                     # id -> CastJob
        self.browser = None
        self.receiver = None
        self.control_server = None         # remote.ControlServer, made when a cast first allows control
        self._was_muted = None
        self._loading_preset = False
        self._build_ui()
        self.root.after(100, self._poll)
        self.root.after(1000, self._tick)
        threading.Thread(target=self._startup_probe, daemon=True).start()
        self.search()

    # ================================================================== layout helpers
    def px(self, n):
        return int(round(n * self.s))

    def _build_ui(self):
        r = self.root
        r.title("MultiCast - connect many screens over Wi-Fi")
        self.s = max(1.0, r.winfo_fpixels("1i") / 96.0)
        px = self.px
        r.geometry(f"{px(1060)}x{px(780)}")
        r.minsize(px(440), px(440))
        r.configure(bg=C["bg"])
        try:
            r.iconbitmap(default=os.path.join(APP_DIR, "assets", "multicast.ico"))
        except tk.TclError:
            pass
        self._style()
        self._wraps = []
        self.header = tk.Canvas(r, height=px(92), highlightthickness=0, bd=0, bg=C["bg"])
        self.header.pack(fill="x")
        self.logo = None
        try:
            img = tk.PhotoImage(file=os.path.join(APP_DIR, "assets", "multicast.png"))
            self.logo = img.subsample(max(1, round(256 / px(64))))
        except tk.TclError:
            pass
        self.header.bind("<Configure>", lambda e: self._draw_header())

        bar = tk.Frame(r, bg=C["bg"])
        bar.pack(fill="x", padx=px(18), pady=(px(12), px(4)))
        self.tab_btns = {}
        for key, text, color in (("send", "📡  Send", C["cyan"]), ("recv", "🖥  Receive", C["pink"]),
                                 ("extend", "🧩  Extra monitor", C["yellow"])):
            b = tk.Label(bar, text=text, font=("Segoe UI Semibold", 11), padx=px(16), pady=px(7), cursor="hand2")
            b.pack(side="left", padx=(0, px(8)))
            b.bind("<Button-1>", lambda e, k=key: self._show_tab(k))
            b.color = color
            self.tab_btns[key] = b
        self.wifi_lbl = tk.Label(bar, text="All devices on the same Wi-Fi", bg=C["bg"], fg=C["muted"], font=("Segoe UI", 9))

        holder = tk.Frame(r, bg=C["bg"])
        holder.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(holder, bg=C["bg"], highlightthickness=0, bd=0)
        sb = ttk.Scrollbar(holder, orient="vertical", command=self.canvas.yview, style="Mc.Vertical.TScrollbar")

        def autohide(lo, hi):
            if float(lo) <= 0.0 and float(hi) >= 1.0:
                sb.pack_forget()
            elif not sb.winfo_ismapped():
                sb.pack(side="right", fill="y", before=self.canvas)
            sb.set(lo, hi)
        self.canvas.configure(yscrollcommand=autohide)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.body = tk.Frame(self.canvas, bg=C["bg"])
        self.body_id = self.canvas.create_window(0, 0, window=self.body, anchor="nw")
        self.body.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", self._on_resize)
        r.bind_all("<MouseWheel>", self._on_wheel)

        self.tabs = {k: tk.Frame(self.body, bg=C["bg"]) for k in ("send", "recv", "extend")}
        self._build_send(self.tabs["send"])
        self._build_recv(self.tabs["recv"])
        self._build_extend(self.tabs["extend"])
        self._show_tab(os.environ.get("MULTICAST_TAB", "send"))
        r.protocol("WM_DELETE_WINDOW", self.on_close)

    def _style(self):
        st = ttk.Style()
        st.theme_use("clam")
        px = self.px
        st.configure(".", background=C["card"], foreground=C["fg"], fieldbackground=C["field"], bordercolor=C["border"],
                     lightcolor=C["field"], darkcolor=C["field"], troughcolor=C["field"], focuscolor=C["cyan"],
                     font=("Segoe UI", 10))
        st.configure("TCombobox", arrowcolor=C["cyan"], background=C["field"], padding=px(5), arrowsize=px(13))
        st.map("TCombobox", fieldbackground=[("readonly", C["field"])], foreground=[("readonly", C["fg"])],
               selectbackground=[("readonly", C["field"])], selectforeground=[("readonly", C["fg"])],
               bordercolor=[("focus", C["cyan"]), ("hover", C["purple"])], arrowcolor=[("hover", "#ffffff")])
        st.configure("TEntry", padding=px(5), insertcolor=C["fg"])
        st.map("TEntry", bordercolor=[("focus", C["cyan"])])
        st.configure("TSpinbox", arrowcolor=C["cyan"], padding=px(4), insertcolor=C["fg"], arrowsize=px(11))
        st.configure("TCheckbutton", background=C["card"], foreground=C["fg"], indicatorbackground=C["field"],
                     indicatorforeground=C["bg"], indicatormargin=px(4), padding=px(2), indicatorsize=px(15))
        st.map("TCheckbutton", indicatorbackground=[("selected", C["cyan"]), ("active", C["border"])],
               background=[("active", C["card"])], foreground=[("disabled", C["muted"])])
        st.configure("Horizontal.TScale", background=C["cyan"], troughcolor=C["field"], bordercolor=C["card"],
                     lightcolor=C["cyan"], darkcolor=C["blue"], sliderlength=px(22), sliderthickness=px(18), gripcount=0)
        st.configure("Mc.Vertical.TScrollbar", arrowsize=px(14), background=C["card2"], troughcolor=C["bg"],
                     bordercolor=C["bg"], arrowcolor=C["muted"], lightcolor=C["card2"], darkcolor=C["card2"])
        for k, v in (("*TCombobox*Listbox.background", C["field"]), ("*TCombobox*Listbox.foreground", C["fg"]),
                     ("*TCombobox*Listbox.selectBackground", C["cyan"]),
                     ("*TCombobox*Listbox.selectForeground", C["bg"]), ("*TCombobox*Listbox.font", ("Segoe UI", 10))):
            self.root.option_add(k, v)

    def _draw_header(self):
        c, px = self.header, self.px
        w, h = c.winfo_width(), c.winfo_height()
        c.delete("all")
        stops = [(0.0, (0x06, 0x7A, 0xB8)), (0.5, (0x7C, 0x3A, 0xED)), (1.0, (0xDB, 0x27, 0x77))]
        step = max(2, w // 160)
        for x in range(0, w, step):
            t = x / max(1, w - 1)
            for (t0, a), (t1, b) in zip(stops, stops[1:]):
                if t0 <= t <= t1:
                    f = (t - t0) / (t1 - t0)
                    col = "#%02x%02x%02x" % tuple(int(a[i] + (b[i] - a[i]) * f) for i in range(3))
                    break
            c.create_rectangle(x, 0, x + step, h, fill=col, outline=col)
        x = px(18)
        if self.logo:
            c.create_image(x, h // 2, image=self.logo, anchor="w")
            x += self.logo.width() + px(14)
        c.create_text(x, h // 2 - px(10), text="Multi", anchor="w", fill="#ffffff", font=("Segoe UI Black", 22), tags="txt")
        tw = c.bbox(c.find_all()[-1])[2]
        c.create_text(tw, h // 2 - px(10), text="Cast", anchor="w", fill=C["yellow"], font=("Segoe UI Black", 22), tags="txt")
        c.create_text(x + px(2), h // 2 + px(20), anchor="w", fill="#E0F2FE", font=("Segoe UI", 10), tags="txt",
                      text="One screen → many screens  ·  many screens → one  ·  extra monitors   —   up to 4K HDR, with sound")
        free = c.bbox("txt")[2] + px(30)
        for i, (fx, fy, k) in enumerate(((0.2, 0.25, 16), (0.5, 0.5, 22), (0.8, 0.2, 14))):   # little screens
            if w - free < px(80):
                break
            s = px(k)
            bx, by = free + (w - free - s * 1.6 - px(16)) * fx, h * fy   # keep every screen inside the header
            c.create_rectangle(bx, by, bx + s * 1.6, by + s, outline="#E0F2FE", width=px(2))
            c.create_line(bx + s * 0.8, by + s, bx + s * 0.8, by + s * 1.25, fill="#E0F2FE", width=px(2))

    def _show_tab(self, key):
        self.current_tab = key
        for k, b in self.tab_btns.items():
            b.configure(bg=b.color if k == key else C["card2"], fg=C["bg"] if k == key else C["fg"])
        for t in self.tabs.values():
            t.pack_forget()
        self.tabs[key].pack(fill="both", expand=True, padx=self.px(18), pady=self.px(8))
        self.canvas.yview_moveto(0)
        if key == "extend":
            self._refresh_extend()
        self.root.after_idle(self._relayout)

    def _on_wheel(self, e):
        if self.canvas.bbox("all") and self.body.winfo_height() > self.canvas.winfo_height():
            self.canvas.yview_scroll(int(-e.delta / 120) * 3, "units")

    def _on_resize(self, e):
        self.canvas.itemconfigure(self.body_id, width=e.width)
        if getattr(self, "_last_w", None) != e.width:
            self._last_w = e.width
            self._relayout()

    def card(self, parent, title, accent, icon=""):
        px = self.px
        outer = tk.Frame(parent, bg=C["card"], highlightthickness=1, highlightbackground=C["border"])
        tk.Frame(outer, bg=accent, height=px(4)).pack(fill="x")
        tk.Label(outer, text=f"{icon}  {title}" if icon else title, bg=C["card"], fg=accent,
                 font=("Segoe UI Semibold", 12)).pack(anchor="w", padx=px(16), pady=(px(10), px(4)))
        inner = tk.Frame(outer, bg=C["card"])
        inner.pack(fill="both", expand=True, padx=px(16), pady=(0, px(14)))
        return outer, inner

    def lbl(self, parent, text="", muted=False, wrap=None, **kw):
        kw.setdefault("font", ("Segoe UI", 9 if muted else 10))
        l = tk.Label(parent, text=text, bg=kw.pop("bg", C["card"]), fg=kw.pop("fg", C["muted"] if muted else C["fg"]),
                     justify="left", anchor="w", **kw)
        if wrap:
            self._wraps.append((l, wrap))
        return l

    # ================================================================== SEND tab
    def _build_send(self, tab):
        px = self.px
        cfg = self.cfg
        self.res_var = tk.StringVar(value=cfg["res"])
        self.fps_var = tk.StringVar(value=str(cfg["fps"]))
        self.codec_var = tk.StringVar(value=cfg["codec"])
        self.vbit_var = tk.IntVar(value=int(cfg["vbit"]))
        self.abit_var = tk.StringVar(value=str(cfg["abit"]))
        self.hdr_var = tk.BooleanVar(value=bool(cfg["hdr"]))
        self.lat_var = tk.StringVar(value=cfg["latency"])
        self.cursor_var = tk.BooleanVar(value=bool(cfg["cursor"]))
        self.mute_var = tk.BooleanVar(value=bool(cfg.get("mute_pc", True)))
        self.off_var = tk.IntVar(value=int(cfg.get("av_offset_ms", 0)))
        self.preset_var = tk.StringVar(value=cfg["preset"])

        # screens to cast to
        self.dev_card, dev = self.card(tab, "Cast to these screens", C["cyan"], "📺")
        top = tk.Frame(dev, bg=C["card"])
        top.pack(fill="x")
        self.dev_hint = self.lbl(top, "Pick one or more. Click again to un-pick.", muted=True)
        self.dev_hint.pack(side="left")
        Btn(top, "⟳  Search", C["cyan"], self.search, small=True).pack(side="right")
        self.dev_list = tk.Frame(dev, bg=C["card"])
        self.dev_list.pack(fill="x", pady=(px(8), 0))
        self.dev_empty = self.lbl(self.dev_list, "Looking for screens…", muted=True)
        self.dev_empty.pack(anchor="w")
        ipf = tk.Frame(dev, bg=C["card"])
        ipf.pack(fill="x", pady=(px(10), 0))
        ipf.columnconfigure(1, weight=1)
        self.lbl(ipf, "Add by IP").grid(row=0, column=0, sticky="w")
        self.ip_var = tk.StringVar(value=cfg.get("manual_ip", ""))
        ttk.Entry(ipf, textvariable=self.ip_var).grid(row=0, column=1, sticky="ew", padx=px(8))
        Btn(ipf, "＋  Add", C["purple"], self.search, small=True).grid(row=0, column=2)
        self.lbl(dev, "📺📱💻 MultiCast app = under 1 s delay.  📡 Google Cast = nothing to install, 3-5 s delay.",
                 muted=True, wrap=0.9).pack(fill="x", pady=(px(8), 0))

        # what to share
        self.src_card, src = self.card(tab, "Share this screen", C["purple"], "🖥")
        src.columnconfigure(0, weight=1)
        self.mon_var = tk.StringVar()
        self.mon_box = ttk.Combobox(src, textvariable=self.mon_var, state="readonly")
        self.mon_box.grid(row=0, column=0, sticky="ew")
        self.mon_box.bind("<<ComboboxSelected>>", lambda e: self._update_notes())
        self.lbl(src, "Have more than one monitor? Start one cast per monitor: e.g. Screen 1 → TV and "
                      "Screen 2 → phone, both at the same time.", muted=True, wrap=0.9
                 ).grid(row=1, column=0, sticky="w", pady=(px(8), 0))

        # quality
        self.q_card, q = self.card(tab, "Quality", C["pink"], "✨")
        self.chip_frame = tk.Frame(q, bg=C["card"])
        self.chip_frame.pack(fill="x")
        self.chips = []
        for (name, _), col in zip(PRESETS.items(), [C["orange"], C["yellow"], C["pink"], C["purple"], C["cyan"], C["green"]]):
            t, _, d = name.partition(" - ")
            ch = Chip(self.chip_frame, self, t, d, col, lambda n=name: self._choose_preset(n))
            ch.key = name
            self.chips.append(ch)
        ch = Chip(self.chip_frame, self, "Custom", "your own settings", C["muted"], lambda: None)
        ch.key = CUSTOM
        self.chips.append(ch)
        self.q_grid = tk.Frame(q, bg=C["card"])
        self.q_grid.pack(fill="x", pady=(px(12), 0))
        self.q_fields = [
            ("Resolution", ttk.Combobox(self.q_grid, textvariable=self.res_var, state="readonly", values=list(RESOLUTIONS), width=14)),
            ("Frame rate", ttk.Combobox(self.q_grid, textvariable=self.fps_var, state="readonly", values=["30", "60"], width=6)),
            ("Video codec", ttk.Combobox(self.q_grid, textvariable=self.codec_var, state="readonly", values=CODECS, width=14)),
            ("Audio (kbps)", ttk.Combobox(self.q_grid, textvariable=self.abit_var, state="readonly",
                                          values=[str(a) for a in AUDIO_BITRATES], width=6)),
            ("Google Cast delay", ttk.Combobox(self.q_grid, textvariable=self.lat_var, state="readonly", values=list(LATENCY), width=14)),
            ("A/V sync (ms)", ttk.Spinbox(self.q_grid, from_=-1000, to=1000, increment=20, textvariable=self.off_var, width=6)),
        ]
        self.q_labels = [self.lbl(self.q_grid, t) for t, _ in self.q_fields]
        bf = tk.Frame(q, bg=C["card"])
        bf.pack(fill="x", pady=(px(12), 0))
        bf.columnconfigure(1, weight=1)
        self.lbl(bf, "Video bitrate").grid(row=0, column=0, sticky="w")
        ttk.Scale(bf, from_=2, to=120, variable=self.vbit_var, orient="horizontal",
                  command=lambda v: self.vbit_var.set(int(float(v)))).grid(row=0, column=1, sticky="ew", padx=px(10))
        self.vbit_lbl = tk.Label(bf, width=8, bg=C["card"], fg=C["cyan"], font=("Segoe UI Semibold", 11))
        self.vbit_lbl.grid(row=0, column=2)
        self.toggles = tk.Frame(q, bg=C["card"])
        self.toggles.pack(fill="x", pady=(px(10), 0))
        self.toggle_ws = [ttk.Checkbutton(self.toggles, text="HDR10 (10-bit colour)", variable=self.hdr_var),
                          ttk.Checkbutton(self.toggles, text="Show mouse pointer", variable=self.cursor_var),
                          ttk.Checkbutton(self.toggles, text="Sound only on the other screens (mute this PC)",
                                          variable=self.mute_var)]
        self.note = tk.Label(q, text="", bg=C["card"], fg=C["orange"], justify="left", anchor="w", font=("Segoe UI", 9))
        self._wraps.append((self.note, 0.9))
        self.note.pack(fill="x", pady=(px(6), 0))
        for v in (self.res_var, self.fps_var, self.codec_var, self.vbit_var, self.abit_var, self.hdr_var):
            v.trace_add("write", lambda *a: self._on_quality_edit())
        self._on_quality_edit(initial=True)

        # action, status, running casts
        self.act = tk.Frame(tab, bg=C["bg"])
        self.go_btn = Btn(self.act, "⚡  Start casting", C["cyan"], self.start_job)
        self.go_btn.pack(fill="x")
        st = tk.Frame(self.act, bg=C["card"], highlightthickness=1, highlightbackground=C["border"])
        st.pack(fill="x", pady=(px(10), 0))
        row = tk.Frame(st, bg=C["card"])
        row.pack(fill="x", padx=px(14), pady=px(10))
        self.dot = tk.Canvas(row, width=px(14), height=px(14), bg=C["card"], highlightthickness=0)
        self.dot.pack(side="left", anchor="n", pady=px(3))
        self.status_var = tk.StringVar(value="Looking for screens and checking this PC…")
        sl = tk.Label(row, textvariable=self.status_var, bg=C["card"], fg=C["fg"], justify="left", anchor="w",
                      font=("Segoe UI Semibold", 10))
        sl.pack(side="left", fill="x", expand=True, padx=(px(8), 0))
        self._wraps.append((sl, 0.85))
        self.status_var.trace_add("write", lambda *a: self._paint_dot())
        self._paint_dot()
        self.jobs_card, self.jobs_box = self.card(self.act, "Casting now", C["green"], "🔴")
        self.jobs_rows = {}
        self.update_go()

    def _paint_dot(self):
        t = self.status_var.get().lower()
        col = (C["green"] if t.startswith("casting") else C["red"] if ("error" in t or "no screen" in t or "fail" in t)
               else C["yellow"] if ("search" in t or "looking" in t or "start" in t) else C["cyan"])
        self.dot.delete("all")
        self.dot.create_oval(self.px(2), self.px(2), self.px(13), self.px(13), fill=col, outline="")

    # ---- device list
    def search(self):
        self.status_var.set("Searching for screens on your Wi-Fi…")
        threading.Thread(target=self._discover, args=(self.ip_var.get().strip(),), daemon=True).start()

    def _discover(self, ip):
        direct, casts = [], []
        t = threading.Thread(target=lambda: direct.extend(netcast.search(3.0)), daemon=True)
        t.start()
        try:
            import pychromecast
            if self.browser:
                try:
                    self.browser.stop_discovery()
                except Exception:  # noqa: BLE001
                    pass
            found, self.browser = pychromecast.get_chromecasts(timeout=6, known_hosts=[ip] if ip else None)
            casts.extend(found)
        except Exception as e:  # noqa: BLE001
            log(f"google cast search failed: {e!r}")
        t.join()
        if ip and not any(d["host"] == ip for d in direct):   # typed address: try it as a MultiCast receiver
            direct.append({"name": ip, "host": ip, "port": netcast.MC_STREAM, "kind": "tv", "app": "multicast", "hevc": True})
        self.q.put(("devices", (direct, casts)))

    def _set_devices(self, direct, casts):
        devs = {}
        for d in direct:
            app = "MultiCast" if d.get("app") == "multicast" else "StormCast"
            busy = f" · showing {d['active']} already" if d.get("active") else ""
            devs[f"d:{d.get('name', d['host'])}"] = dict(name=d.get("name", d["host"]), kind=d.get("kind", "tv"),
                                                        sub=f"{app} app · <1 s · {d['host']}{busy}", type="direct", obj=d)
        for c in casts:
            devs[f"c:{c.name}"] = dict(name=c.name, kind="cast", sub="Google Cast · 3-5 s", type="cast", obj=c)
        self.devices = devs
        self.selected &= set(devs) | set(self.cfg.get("selected", []))
        for w in self.dev_list.winfo_children():
            w.destroy()
        self.rows = {}
        if not devs:
            self.lbl(self.dev_list, "No screens found. Open MultiCast on the TV / phone / PC (it waits to receive), "
                                    "check they're on the same Wi-Fi, then Search again.", muted=True, wrap=0.85).pack(anchor="w")
        for key in sorted(devs, key=lambda k: (devs[k]["type"] != "direct", devs[k]["name"].lower())):
            row = DeviceRow(self.dev_list, self, key, devs[key])
            row.pack(fill="x", pady=self.px(3))
            self.rows[key] = row
        self._relayout(force=True)
        self.update_go()
        n = len(devs)
        self.status_var.set(f"Found {n} screen{'s' if n != 1 else ''}. Pick the ones to cast to, then press Start."
                            if n else "No screen found yet.")

    def toggle_device(self, key):
        self.selected ^= {key}
        if key in getattr(self, "rows", {}):
            self.rows[key].paint()
        self.update_go()

    def chosen(self):
        return [self.devices[k] for k in self.selected if k in self.devices]

    def update_go(self):
        n = len(self.chosen())
        self.go_btn.config(text=f"⚡  Cast to {n} screen{'s' if n != 1 else ''}" if n else "⚡  Pick a screen to cast to",
                           state="normal" if n else "disabled")

    # ---- quality
    def _choose_preset(self, name):
        p = PRESETS[name]
        self._loading_preset = True
        self.res_var.set(p["res"])
        self.fps_var.set(str(p["fps"]))
        self.codec_var.set(p["codec"])
        self.vbit_var.set(p["vbit"])
        self.abit_var.set(str(p["abit"]))
        self.hdr_var.set(p["hdr"])
        self._loading_preset = False
        self.preset_var.set(name)
        self._on_quality_edit()

    def _on_quality_edit(self, initial=False):
        self.vbit_lbl.config(text=f"{self.vbit_var.get()} Mbps")
        if not self._loading_preset and not initial:
            cur = self._collect()
            self.preset_var.set(next((n for n, p in PRESETS.items() if all(str(cur[k]) == str(v) for k, v in p.items())),
                                     CUSTOM))
        if self.hdr_var.get() and self.codec_var.get() != "HEVC (H.265)":
            self.codec_var.set("HEVC (H.265)")
        for ch in self.chips:
            ch.paint(ch.key == self.preset_var.get())
        self._update_notes()

    def _update_notes(self):
        notes = []
        if self.hdr_var.get():
            states = windows_hdr_states()
            idx = max(0, self.mon_box.current())
            if not (states[idx] if idx < len(states) else any(states)):
                notes.append("Windows HDR is OFF for this screen, so it will be sent as SDR "
                             "(Settings > System > Display > Use HDR).")
        if self.encoders and self.hdr_var.get() and not pick_encoder(self.encoders, "HEVC (H.265)", True):
            notes.append("This PC has no 10-bit HEVC encoder; HDR is not available.")
        if self.codec_var.get() == "H.264" and self.res_var.get() == "2160p (4K)" and self.fps_var.get() == "60":
            notes.append("Many TVs cannot play H.264 at 4K 60 fps; use HEVC for 4K.")
        if self.vbit_var.get() > 40:
            notes.append("Above ~40 Mbps needs strong 5 GHz Wi-Fi, and every extra screen adds the same again.")
        self.note.config(text="  ".join(notes))

    def _collect(self):
        return dict(preset=self.preset_var.get(), res=self.res_var.get(), fps=int(self.fps_var.get()),
                    codec=self.codec_var.get(), vbit=int(self.vbit_var.get()), abit=int(self.abit_var.get()),
                    hdr=bool(self.hdr_var.get()), latency=self.lat_var.get(), cursor=bool(self.cursor_var.get()),
                    mute_pc=bool(self.mute_var.get()), av_offset_ms=int(self.off_var.get() or 0),
                    monitor=max(0, self.mon_box.current()), manual_ip=self.ip_var.get().strip(),
                    port=int(self.cfg.get("port", 8765)))

    # ---- casting
    def start_job(self):
        chosen = self.chosen()
        if not chosen:
            return
        if not self.monitors:
            messagebox.showwarning("MultiCast", "No screen to capture yet. Wait a moment and try again.")
            return
        cfg = self._collect()
        if cfg["hdr"]:
            states = windows_hdr_states()
            if not (states[cfg["monitor"]] if cfg["monitor"] < len(states) else any(states)):
                cfg["hdr"] = False
        busy = [j for j in self.jobs.values() if j.src[0] == cfg["monitor"]]
        if busy:   # same monitor already casting: add the screens to that cast instead of encoding twice
            self._add_to_job(busy[0], chosen)
            return
        self.cfg.update(cfg, selected=sorted(self.selected))
        self._save()
        directs = [d["obj"] for d in chosen if d["type"] == "direct"]
        casts = [d["obj"] for d in chosen if d["type"] == "cast"]
        job = CastJob(self.q, cfg, self.monitors[cfg["monitor"]], self.ffmpeg, self.encoders, directs, casts,
                      socket.gethostname())
        job.targets_label = ", ".join(d["name"] for d in chosen)
        self.jobs[job.id] = job
        job.start()
        self.status_var.set(f"Starting: Screen {cfg['monitor'] + 1} → {job.targets_label}")
        self._update_mute()
        self._render_jobs()

    def _add_to_job(self, job, chosen):
        names = set(job.screens())
        added = []
        for d in chosen:
            if d["name"] in names:
                continue
            try:
                if d["type"] == "direct":
                    job.add_direct(d["obj"])
                else:
                    job.add_cast(d["obj"])
                added.append(d["name"])
            except Exception as e:  # noqa: BLE001
                messagebox.showwarning("MultiCast", f"Could not add {d['name']}: {e}")
        if added:
            self.status_var.set(f"Added {', '.join(added)} to Screen {job.src[0] + 1}.")

    def stop_job(self, jid):
        job = self.jobs.pop(jid, None)
        if job:
            threading.Thread(target=job.stop, daemon=True).start()
        self._update_mute()
        self._render_jobs()
        if not self.jobs:
            self.status_var.set("Stopped.")

    def _update_mute(self):
        want = any(j.cfg.get("mute_pc") for j in self.jobs.values())
        try:
            if want and self._was_muted is None:
                self._was_muted = winmute.get_mute()
                winmute.set_mute(True)
            elif not want and self._was_muted is not None:
                winmute.set_mute(self._was_muted)
                self._was_muted = None
        except Exception as e:  # noqa: BLE001
            log(f"mute failed: {e!r}")

    def _render_jobs(self):
        px = self.px
        for w in self.jobs_box.winfo_children():
            w.destroy()
        self.jobs_rows = {}
        if not self.jobs:
            self.jobs_card.pack_forget()
            return
        if not self.jobs_card.winfo_ismapped():
            self.jobs_card.pack(fill="x", pady=(px(14), 0))
        for jid, job in self.jobs.items():
            r = tk.Frame(self.jobs_box, bg=C["card2"], highlightthickness=1, highlightbackground=C["border"])
            r.pack(fill="x", pady=px(4))
            txt = tk.Frame(r, bg=C["card2"])
            txt.pack(side="left", fill="x", expand=True, padx=px(10), pady=px(8))
            title = tk.Label(txt, bg=C["card2"], fg=C["fg"], font=("Segoe UI Semibold", 10), anchor="w", justify="left")
            title.pack(fill="x")
            sub = tk.Label(txt, bg=C["card2"], fg=C["muted"], font=("Segoe UI", 9), anchor="w", justify="left")
            sub.pack(fill="x")
            self._wraps.append((title, 0.6))
            self._wraps.append((sub, 0.6))
            bx = tk.Frame(r, bg=C["card2"])
            bx.pack(side="right", padx=px(8))
            Btn(bx, "＋ Add picked", C["purple"], lambda j=job: self._add_to_job(j, self.chosen()), small=True).pack(
                side="left", padx=px(3))
            Btn(bx, "🖱 Block control" if job.control_code else "🖱 Allow control",
                C["orange"] if job.control_code else C["cyan"], lambda j=job: self.toggle_control(j),
                small=True).pack(side="left", padx=px(3))
            Btn(bx, "■ Stop", C["red"], lambda i=jid: self.stop_job(i), small=True).pack(side="left", padx=px(3))
            self.jobs_rows[jid] = (title, sub)
        self._tick(once=True)
        self._relayout(force=True)

    def _tick(self, once=False):
        for jid, (title, sub) in list(self.jobs_rows.items()):
            job = self.jobs.get(jid)
            if not job:
                continue
            screens = job.screens()
            title.config(text=f"Screen {job.src[0] + 1}  →  " + (", ".join(screens) if screens else job.targets_label + " (connecting…)"))
            fps = f" · encoding {job.fps_now:.0f} fps" if job.fps_now else ""
            warn = ""
            if job.fps_now and job.fps_now < 0.85 * job.cfg["fps"]:
                warn = "  ⚠ this PC can't keep up: lower the resolution or frame rate"
            ctl = ""
            if job.control_code:
                who = job.controllers()
                ctl = (f"\n🖱 Control allowed · code {job.control_code}" +
                       (f" · controlled by {', '.join(who)}" if who else " · waiting for a screen to use it"))
            sub.config(text=(job.summary or "starting…") + fps + warn + ctl)
        if self.receiver:
            self._render_rx()
        if not once:
            self.root.after(1000, self._tick)

    def toggle_control(self, job):
        """Lets the PCs receiving this cast use their mouse and keyboard here (and stops it again)."""
        if job.control_code:
            job.revoke_control()
            self.status_var.set(f"Control of Screen {job.src[0] + 1} is switched off.")
            self._render_jobs()
            return
        if not messagebox.askyesno(
                "MultiCast - allow control",
                "Let the PCs that receive this cast use their mouse and keyboard on this PC?\n\n"
                "They will be able to click, type and open anything on this screen, as if they were sitting here. "
                "Only PCs that are receiving this cast and know the code can do it.\n\n"
                "You can switch it off at any time with \"Block control\" or by stopping the cast."):
            return
        try:
            if not self.control_server:
                self.control_server = remote.ControlServer()
            code = job.allow_control(self.control_server)
        except OSError as e:
            messagebox.showerror("MultiCast", f"Could not allow control: {e}")
            return
        self.status_var.set(f"Control allowed. On the receiving PC press 🖱 Control and type the code {code}.")
        self._render_jobs()

    # ================================================================== RECEIVE tab
    def _build_recv(self, tab):
        px = self.px
        self.rx_layout = tk.StringVar(value=self.cfg.get("rx_layout", "grid"))
        self.rx_top = tk.BooleanVar(value=bool(self.cfg.get("rx_top", False)))
        card, inner = self.card(tab, "Show other screens on this PC", C["pink"], "🖥")
        card.pack(fill="x")
        for n, text, col in (("1", "Press “Start receiving”. This PC then shows up on your phones, TVs and other PCs.", C["yellow"]),
                             ("2", "On each phone / PC open MultiCast (or StormCast), pick this PC and start casting. "
                                   "Several can cast here at the same time.", C["pink"]),
                             ("3", "Choose how to arrange them below. Sound plays from one at a time: pick it with 🔊.",
                              C["green"])):
            rw = tk.Frame(inner, bg=C["card"])
            rw.pack(fill="x", pady=px(4))
            tk.Label(rw, text=n, bg=col, fg=C["bg"], font=("Segoe UI Black", 10), width=2).pack(side="left", anchor="n")
            self.lbl(rw, text, wrap=0.85).pack(side="left", fill="x", expand=True, padx=(px(10), 0))

        lay, li = self.card(tab, "Arrange", C["purple"], "🧩")
        lay.pack(fill="x", pady=(px(14), 0))
        self.lay_frame = tk.Frame(li, bg=C["card"])
        self.lay_frame.pack(fill="x")
        self.lay_chips = []
        for key, t, d, col in (("grid", "Grid", "all of them side by side on one monitor", C["cyan"]),
                               ("spread", "One per monitor", "1st on monitor 1, 2nd on monitor 2, …", C["purple"]),
                               ("solo", "Full screen", "one at a time, full screen (pick with ⛶)", C["pink"])):
            ch = Chip(self.lay_frame, self, t, d, col, lambda k=key: self._set_layout(k))
            ch.key = key
            self.lay_chips.append(ch)
        row = tk.Frame(li, bg=C["card"])
        row.pack(fill="x", pady=(px(10), 0))
        row.columnconfigure(1, weight=1)
        self.lbl(row, "Monitor").grid(row=0, column=0, sticky="w")
        self.rx_mon_var = tk.StringVar()
        self.rx_mon_box = ttk.Combobox(row, textvariable=self.rx_mon_var, state="readonly")
        self.rx_mon_box.grid(row=0, column=1, sticky="ew", padx=(px(8), 0))
        self.rx_mon_box.bind("<<ComboboxSelected>>", lambda e: self._set_layout(self.rx_layout.get()))
        ttk.Checkbutton(li, text="Keep the video windows on top", variable=self.rx_top,
                        command=lambda: self._set_layout(self.rx_layout.get())).pack(anchor="w", pady=(px(8), 0))
        self._fill_rx_monitors()
        self._paint_layout()

        self.rx_btn = Btn(tab, "Start receiving", C["pink"], self.toggle_receiver)
        self.rx_btn.pack(fill="x", pady=(px(14), 0))
        self.rx_status = tk.StringVar(value=f"This PC will appear as \"{socket.gethostname()}\" "
                                            f"({', '.join(sorted(netcast.local_ips())) or '?'}).")
        stl = tk.Label(tab, textvariable=self.rx_status, bg=C["bg"], fg=C["fg"], justify="left", anchor="w",
                       font=("Segoe UI", 10))
        stl.pack(fill="x", pady=(px(10), 0))
        self._wraps.append((stl, 0.95))
        self.rx_card, self.rx_box = self.card(tab, "Showing now", C["green"], "🔴")
        self._rx_sig = None

    def _fill_rx_monitors(self):
        self.winmons = winmon.monitors()
        vals = [f"Monitor {i + 1}: {m['w']}x{m['h']}" + (" (main)" if m["primary"] else "") + (" · virtual" if m["virtual"] else "")
                for i, m in enumerate(self.winmons)]
        self.rx_mon_box["values"] = vals
        if vals:
            self.rx_mon_box.current(min(int(self.cfg.get("rx_monitor", 0)), len(vals) - 1))

    def _paint_layout(self):
        for ch in self.lay_chips:
            ch.paint(ch.key == self.rx_layout.get())

    def _set_layout(self, key):
        self.rx_layout.set(key)
        self._paint_layout()
        if self.receiver:
            solo = self.receiver.solo_num
            if key == "solo" and solo is None:
                lst = self.receiver.list()
                solo = lst[0]["num"] if lst else None
            self.receiver.set_layout(key, max(0, self.rx_mon_box.current()), self.rx_top.get())
            if key == "solo":
                self.receiver.set_solo(solo)

    def toggle_receiver(self):
        if self.receiver:
            self.receiver.stop()
            self.receiver = None
            self.rx_btn.config(text="Start receiving")
            self.rx_status.set("Stopped receiving.")
            self._render_rx()
            return
        ffplay = self.ffmpeg and os.path.join(os.path.dirname(self.ffmpeg), "ffplay.exe")
        if not ffplay or not os.path.isfile(ffplay):
            messagebox.showerror("MultiCast", "ffplay.exe was not found next to FFmpeg. Run setup.ps1 again.")
            return
        try:
            self.receiver = netcast.GridReceiver(ffplay, socket.gethostname(), lambda: self.q.put(("rx", None)))
            self.receiver.on_pause = lambda paused: self.q.put(
                ("rxmsg", "Control paused: your mouse and keyboard work on this PC. Ctrl+Alt+End resumes." if paused
                 else "Control resumed."))
            self.receiver.start()
            self.receiver.set_layout(self.rx_layout.get(), max(0, self.rx_mon_box.current()), self.rx_top.get())
        except OSError as e:
            self.receiver = None
            messagebox.showerror("MultiCast", f"Could not start receiving (is MultiCast already receiving?): {e}")
            return
        self.rx_btn.config(text="Stop receiving")
        self.rx_status.set(f"Waiting… This PC is \"{socket.gethostname()}\" ({', '.join(sorted(netcast.local_ips()))}). "
                           f"Up to {netcast.PC_SLOTS} screens at once.")

    def _render_rx(self):
        px = self.px
        items = self.receiver.list() if self.receiver else []
        sig = tuple((i["num"], i["name"], i["w"], i["h"], i["audio"], i["solo"], i["control"], i["can_control"])
                    for i in items)
        if sig == self._rx_sig:
            return
        self._rx_sig = sig
        for w in self.rx_box.winfo_children():
            w.destroy()
        if not items:
            self.rx_card.pack_forget()
            if self.receiver:
                self.rx_status.set(f"Waiting… This PC is \"{socket.gethostname()}\" "
                                   f"({', '.join(sorted(netcast.local_ips()))}).")
            return
        if not self.rx_card.winfo_ismapped():
            self.rx_card.pack(fill="x", pady=(px(14), px(10)))
        self.rx_status.set(f"Showing {len(items)} screen{'s' if len(items) != 1 else ''}. Double-click a video to make "
                           f"it full screen; Esc / q closes it.")
        for it in items:
            r = tk.Frame(self.rx_box, bg=C["card2"], highlightthickness=1,
                         highlightbackground=C["green"] if it["audio"] else C["border"])
            r.pack(fill="x", pady=px(4))
            t = tk.Frame(r, bg=C["card2"])
            t.pack(side="left", fill="x", expand=True, padx=px(10), pady=px(8))
            tk.Label(t, text=f"{'🔊 ' if it['audio'] else ''}{it['name']}", bg=C["card2"], fg=C["fg"],
                     font=("Segoe UI Semibold", 10), anchor="w").pack(fill="x")
            tk.Label(t, text=f"{it['w']}x{it['h']} · {it['codec'].upper()}" if it["w"] else "connecting…",
                     bg=C["card2"], fg=C["muted"], font=("Segoe UI", 9), anchor="w").pack(fill="x")
            bx = tk.Frame(r, bg=C["card2"])
            bx.pack(side="right", padx=px(8))
            n = it["num"]
            Btn(bx, "🔊 Sound", C["green"] if it["audio"] else C["muted"], lambda n=n: self.receiver.set_audio(n),
                small=True).pack(side="left", padx=px(3))
            Btn(bx, "⛶ Back to grid" if it["solo"] else "⛶ Full screen", C["pink"],
                lambda n=n, s=it["solo"]: self._solo(None if s else n), small=True).pack(side="left", padx=px(3))
            if it["can_control"]:
                Btn(bx, "🖱 Stop control" if it["control"] else "🖱 Control", C["orange"] if it["control"] else C["cyan"],
                    lambda n=n, on=it["control"], nm=it["name"]: self.toggle_rx_control(n, nm, on),
                    small=True).pack(side="left", padx=px(3))
            Btn(bx, "✕", C["red"], lambda n=n: self.receiver.disconnect(n), small=True).pack(side="left", padx=px(3))
        self._relayout(force=True)

    def toggle_rx_control(self, num, name, on):
        if not self.receiver:
            return
        if on:
            self.receiver.release_control(num)
            self.rx_status.set(f"Stopped controlling {name}.")
            return
        code = simpledialog.askstring("MultiCast - control " + name,
                                      f"Type the 6-digit code shown on {name}\n"
                                      "(there: Send tab → Casting now → 🖱 Allow control).", parent=self.root)
        if not code:
            return
        self.rx_status.set(f"Connecting to {name}…")

        def go():
            try:
                self.receiver.control(num, code.strip())
                self.q.put(("rxmsg", f"Controlling {name}: click its window, then use your mouse and keyboard. "
                                     f"Ctrl+Alt+End pauses and resumes."))
            except PermissionError as e:
                self.q.put(("rxerr", f"{name} said no: {e}"))
            except OSError as e:
                self.q.put(("rxerr", f"Could not reach {name} for control: {e}"))
        threading.Thread(target=go, daemon=True).start()

    def _solo(self, num):
        if not self.receiver:
            return
        if num is None:
            self.rx_layout.set("grid" if self.rx_layout.get() == "solo" else self.rx_layout.get())
            self._paint_layout()
            self.receiver.set_layout(self.rx_layout.get(), max(0, self.rx_mon_box.current()), self.rx_top.get())
        else:
            self.rx_layout.set("solo")
            self._paint_layout()
            self.receiver.set_layout("solo", max(0, self.rx_mon_box.current()), self.rx_top.get())
            self.receiver.set_solo(num)

    # ================================================================== EXTEND tab
    def _build_extend(self, tab):
        px = self.px
        card, inner = self.card(tab, "Use a TV, phone or another PC as an extra monitor", C["yellow"], "🧩")
        card.pack(fill="x")
        self.lbl(inner, "Normal casting mirrors a screen you already have. To get a NEW screen (drag windows onto it, "
                        "like a second monitor), Windows needs a virtual monitor. MultiCast then casts that virtual "
                        "monitor to the device you choose.", wrap=0.9).pack(fill="x")
        self.ext_state = self.lbl(inner, "", wrap=0.9, font=("Segoe UI Semibold", 10))
        self.ext_state.pack(fill="x", pady=(px(10), 0))
        steps = tk.Frame(inner, bg=C["card"])
        steps.pack(fill="x", pady=(px(8), 0))
        for n, text, col in (("1", "Install the free, open-source Virtual Display Driver (once). It adds a virtual monitor "
                                   "to Windows.", C["yellow"]),
                             ("2", "In Windows Settings > System > Display, set it to “Extend these displays” and choose "
                                   "its size (e.g. 1920x1080 or 3840x2160).", C["pink"]),
                             ("3", "In the Send tab, choose that virtual monitor under “Share this screen”, pick the TV / "
                                   "phone / PC and start casting. Drag windows onto it.", C["green"])):
            rw = tk.Frame(steps, bg=C["card"])
            rw.pack(fill="x", pady=px(4))
            tk.Label(rw, text=n, bg=col, fg=C["bg"], font=("Segoe UI Black", 10), width=2).pack(side="left", anchor="n")
            self.lbl(rw, text, wrap=0.85).pack(side="left", fill="x", expand=True, padx=(px(10), 0))
        btns = tk.Frame(inner, bg=C["card"])
        btns.pack(fill="x", pady=(px(12), 0))
        Btn(btns, "⬇  Get the Virtual Display Driver", C["yellow"], lambda: webbrowser.open(VDD_URL), small=True).pack(
            side="left", padx=(0, px(6)))
        Btn(btns, "🖥  Display settings", C["purple"], lambda: os.startfile("ms-settings:display"), small=True).pack(
            side="left", padx=(0, px(6)))
        Btn(btns, "⟳  Check again", C["cyan"], self._refresh_extend, small=True).pack(side="left")
        c2, i2 = self.card(tab, "Tips", C["cyan"], "💡")
        c2.pack(fill="x", pady=(px(14), px(10)))
        self.lbl(i2, "• Phone or TV as extra monitor: pick “Native (screen size)” or 1080p and 60 fps for smooth "
                     "scrolling.\n• Two extra monitors: add two virtual monitors and start one cast for each.\n"
                     "• The mouse moves onto the extra monitor as usual; type and click from this PC.", wrap=0.9).pack(fill="x")

    def _refresh_extend(self):
        self.winmons = winmon.monitors()
        virt = [i for i, m in enumerate(self.winmons) if m["virtual"]]
        if virt:
            txt = "✅ Virtual monitor ready: " + ", ".join(
                f"Monitor {i + 1} ({self.winmons[i]['w']}x{self.winmons[i]['h']})" for i in virt) + \
                ". Choose it in the Send tab under “Share this screen”."
            col = C["green"]
        elif winmon.has_virtual_display_driver():
            txt = "The Virtual Display Driver is installed but no virtual monitor is switched on. Turn it on in " \
                  "Display settings (Extend these displays)."
            col = C["yellow"]
        else:
            txt = "No virtual monitor found yet. Follow the steps below."
            col = C["orange"]
        self.ext_state.config(text=txt, fg=col)
        if self.ffmpeg:
            threading.Thread(target=lambda: self.q.put(("monitors", probe_monitors(self.ffmpeg))), daemon=True).start()
        self._fill_rx_monitors()

    # ================================================================== responsive layout
    def _relayout(self, force=False):
        if not hasattr(self, "dev_card"):
            return
        px = self.px
        w = max(1, self.canvas.winfo_width() - px(36))
        wide = w >= px(980)
        if force or getattr(self, "_wide", None) != wide:
            self._wide = wide
            tab = self.tabs["send"]
            for f in (self.dev_card, self.src_card, self.q_card, self.act):
                f.grid_forget()
            if wide:
                tab.columnconfigure(0, weight=5, uniform="c")
                tab.columnconfigure(1, weight=6, uniform="c")
                self.dev_card.grid(row=0, column=0, sticky="new", padx=(0, px(8)))
                self.src_card.grid(row=1, column=0, sticky="new", padx=(0, px(8)), pady=(px(14), 0))
                self.act.grid(row=2, column=0, sticky="new", padx=(0, px(8)), pady=(px(14), px(10)))
                self.q_card.grid(row=0, column=1, rowspan=3, sticky="new", padx=(px(8), 0))
            else:
                tab.columnconfigure(0, weight=1, uniform="")
                tab.columnconfigure(1, weight=0, uniform="")
                self.dev_card.grid(row=0, column=0, sticky="ew")
                self.src_card.grid(row=1, column=0, sticky="ew", pady=(px(14), 0))
                self.q_card.grid(row=2, column=0, sticky="ew", pady=(px(14), 0))
                self.act.grid(row=3, column=0, sticky="ew", pady=(px(14), px(10)))
        qw = w * 6 / 11 if wide else w
        pairs = 2 if qw >= px(500) else 1
        if force or getattr(self, "_pairs", None) != pairs:
            self._pairs = pairs
            for i in range(4):
                self.q_grid.columnconfigure(i, weight=0)
            for i, ((_, wdg), lab) in enumerate(zip(self.q_fields, self.q_labels)):
                r_, c_ = divmod(i, pairs)
                lab.grid(row=r_, column=2 * c_, sticky="w", pady=px(4), padx=(px(16) if c_ else 0, px(8)))
                wdg.grid(row=r_, column=2 * c_ + 1, sticky="ew", pady=px(4))
                self.q_grid.columnconfigure(2 * c_ + 1, weight=1)
            for i, t in enumerate(self.toggle_ws):
                t.grid_forget()
                t.grid(row=i if pairs == 1 else (0 if i < 2 else 1), column=0 if pairs == 1 else (i % 2 if i < 2 else 0),
                       sticky="w", padx=(0, px(18)), columnspan=1 if (pairs == 1 or i < 2) else 2)
        if w >= px(800):
            self.wifi_lbl.pack(side="right")
        else:
            self.wifi_lbl.pack_forget()
        cols = max(2, min(4, int(qw // px(150))))
        if force or getattr(self, "_chip_cols", None) != cols:
            self._chip_cols = cols
            for i in range(7):
                self.chip_frame.columnconfigure(i, weight=1 if i < cols else 0, uniform="chip" if i < cols else "")
            for i, ch in enumerate(self.chips):
                ch.grid(row=i // cols, column=i % cols, sticky="nsew", padx=px(3), pady=px(3))
        for ch in self.chips:
            ch.d.configure(wraplength=max(px(80), int((qw - px(40)) / cols) - px(24)))
        lcols = 3 if w >= px(620) else 1
        if force or getattr(self, "_lay_cols", None) != lcols:
            self._lay_cols = lcols
            for i in range(3):
                self.lay_frame.columnconfigure(i, weight=1 if i < lcols else 0, uniform="lay" if i < lcols else "")
            for i, ch in enumerate(self.lay_chips):
                ch.grid(row=i // lcols, column=i % lcols, sticky="nsew", padx=px(3), pady=px(3))
        for ch in self.lay_chips:
            ch.d.configure(wraplength=max(px(120), int((w - px(60)) / lcols) - px(30)))
        left = w * 5 / 11 if wide else w
        self._wraps = [(l, s) for l, s in self._wraps if l.winfo_exists()]
        for lab, share in self._wraps:
            path = str(lab) + "."
            base = (qw if path.startswith(str(self.q_card) + ".") else
                    left if path.startswith(str(self.tabs["send"]) + ".") else w)
            lab.configure(wraplength=max(px(200), int(base * share)))

    # ================================================================== background work
    def _startup_probe(self):
        if not self.ffmpeg:
            self.q.put(("fatal", "FFmpeg was not found. Run setup.ps1 first (it installs FFmpeg)."))
            return
        self.q.put(("monitors", probe_monitors(self.ffmpeg)))
        self.q.put(("encoders", probe_encoders(self.ffmpeg)))

    def _poll(self):
        try:
            while True:
                kind, val = self.q.get_nowait()
                if kind == "devices":
                    self._set_devices(*val)
                elif kind == "monitors":
                    self.monitors = val
                    self.winmons = winmon.monitors()
                    names = []
                    for i, w, h in val:
                        m = self.winmons[i] if i < len(self.winmons) else {}
                        names.append(f"Screen {i + 1}: {w}x{h}" + (" (main)" if m.get("primary") else "") +
                                     (" · virtual monitor" if m.get("virtual") else ""))
                    self.mon_box["values"] = names
                    if val:
                        self.mon_box.current(min(int(self.cfg.get("monitor", 0)), len(val) - 1))
                    self._update_notes()
                elif kind == "encoders":
                    self.encoders = val
                    hw = [e for e in val if not e.startswith("lib")]
                    log("encoders: " + ", ".join(val))
                    if not hw:
                        self.status_var.set("No hardware encoder found: 4K will be slow on this PC.")
                    self._update_notes()
                elif kind == "fatal":
                    self.status_var.set(val)
                    self.go_btn.config(state="disabled")
                elif kind == "rx":
                    self._render_rx()
                elif kind == "rxmsg":
                    self.rx_status.set(val)
                elif kind == "rxerr":
                    self.rx_status.set(val)
                    messagebox.showwarning("MultiCast", val)
                elif kind in ("status", "started", "joined", "left", "warn", "error", "empty", "control"):
                    jid, text = val
                    job = self.jobs.get(jid)
                    if not job:
                        continue
                    if kind == "status":
                        self.status_var.set(text)
                    elif kind == "started":
                        self.status_var.set(f"Casting Screen {job.src[0] + 1}: {text}")
                    elif kind == "control":
                        self.status_var.set(text)
                    elif kind == "joined":
                        self.status_var.set(f"Casting · {text} joined.")
                    elif kind == "left":
                        self.status_var.set(f"{text} stopped receiving.")
                    elif kind == "warn":
                        messagebox.showwarning("MultiCast", text)
                    elif kind == "empty":
                        self.stop_job(jid)
                        self.status_var.set("Every screen stopped receiving, so the cast was stopped.")
                    elif kind == "error":
                        self.stop_job(jid)
                        self.status_var.set("Stopped because of an error.")
                        messagebox.showerror("MultiCast", text)
                    self._tick(once=True)
        except queue.Empty:
            pass
        self.root.after(150, self._poll)

    def _save(self):
        try:
            with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump(self.cfg, f, indent=2)
        except OSError:
            pass

    def on_close(self):
        self.cfg.update(self._collect(), selected=sorted(self.selected), rx_layout=self.rx_layout.get(),
                        rx_monitor=max(0, self.rx_mon_box.current()), rx_top=bool(self.rx_top.get()))
        self._save()
        for job in list(self.jobs.values()):
            job.stop()
        self.jobs.clear()
        self._update_mute()
        if self.receiver:
            self.receiver.stop()
        if self.control_server:
            self.control_server.stop()
        if self.browser:
            try:
                self.browser.stop_discovery()
            except Exception:  # noqa: BLE001
                pass
        self.root.destroy()


def main():
    try:
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)
    except Exception:  # noqa: BLE001
        pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        ff = find_ffmpeg()
        print("ffmpeg:", ff)
        print("monitors:", probe_monitors(ff))
        print("windows monitors:", winmon.monitors())
        print("virtual display driver:", winmon.has_virtual_display_driver())
        print("encoders:", probe_encoders(ff))
        print("windows HDR per display:", windows_hdr_states())
        sys.exit(0)
    main()
