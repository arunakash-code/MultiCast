"""
MultiCast capture + encode pipeline (Windows): one encode of a screen, sent to many screens.

  Desktop Duplication (FFmpeg ddagrab, 8-bit SDR or 10-bit HDR) + WASAPI loopback audio (PyAudioWPatch)
  -> hardware HEVC/H.264 encoder (Intel QSV / NVIDIA NVENC / AMD AMF, software fallback)
  -> MultiCast / StormCast receivers: direct low-delay stream (FanOutSender), any number at once
  -> Google Cast TVs: low-latency HLS from the same encode (FFmpeg tee), any number at once
"""
import ctypes
import http.server
import json
import os
import queue
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

import netcast
from functools import partial

APP_DIR = os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE = os.path.join(APP_DIR, "settings.json")
LOG_FILE = os.path.join(APP_DIR, "multicast.log")
CREATE_NO_WINDOW = 0x08000000

PRESETS = {
    "Maximum - 4K HDR10, 30 fps, 35 Mbps": dict(res="2160p (4K)", fps=30, hdr=True, codec="HEVC (H.265)", vbit=35, abit=320),
    "Ultra - 4K, 60 fps, 30 Mbps": dict(res="2160p (4K)", fps=60, hdr=False, codec="HEVC (H.265)", vbit=30, abit=320),
    "Studio - 4K, 60 fps, 60 Mbps (strong 5 GHz Wi-Fi)": dict(res="2160p (4K)", fps=60, hdr=False, codec="HEVC (H.265)", vbit=60, abit=320),
    "High - 1440p, 60 fps, 20 Mbps": dict(res="1440p", fps=60, hdr=False, codec="HEVC (H.265)", vbit=20, abit=256),
    "Balanced - 1080p, 60 fps, 12 Mbps": dict(res="1080p", fps=60, hdr=False, codec="H.264", vbit=12, abit=192),
    "Data saver - 720p, 30 fps, 5 Mbps": dict(res="720p", fps=30, hdr=False, codec="H.264", vbit=5, abit=128),
}
CUSTOM = "Custom"
RESOLUTIONS = {
    "Native (screen size)": None,
    "2160p (4K)": (3840, 2160),
    "1440p": (2560, 1440),
    "1080p": (1920, 1080),
    "720p": (1280, 720),
}
CODECS = ["HEVC (H.265)", "H.264"]
LATENCY = {"Low (1 s segments)": 1, "Stable (2 s segments)": 2}
AUDIO_BITRATES = [320, 256, 192, 128]

DEFAULTS = dict(preset="Ultra - 4K, 60 fps, 30 Mbps", **PRESETS["Ultra - 4K, 60 fps, 30 Mbps"],
                latency="Low (1 s segments)", cursor=True, mute_pc=True, av_offset_ms=0, monitor=0,
                tv="", manual_ip="", port=8765)


def log(msg):
    line = time.strftime("%H:%M:%S ") + msg
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------------- FFmpeg

def find_ffmpeg():
    candidates = [
        os.path.join(APP_DIR, "ffmpeg", "bin", "ffmpeg.exe"),
        os.path.join(APP_DIR, "ffmpeg.exe"),
        shutil.which("ffmpeg"),
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe"),
    ]
    pkgs = os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages")
    if os.path.isdir(pkgs):
        for d in os.listdir(pkgs):
            if "ffmpeg" in d.lower():
                for root, _, files in os.walk(os.path.join(pkgs, d)):
                    if "ffmpeg.exe" in files:
                        candidates.append(os.path.join(root, "ffmpeg.exe"))
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return None


def run_quiet(args, timeout=20):
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                           creationflags=CREATE_NO_WINDOW, errors="replace")
        return p.returncode, p.stdout + p.stderr
    except (subprocess.TimeoutExpired, OSError) as e:
        return -1, str(e)


def probe_monitors(ffmpeg):
    """Return [(index, width, height)] for each screen Desktop Duplication can capture."""
    mons = []
    for i in range(6):
        rc, out = run_quiet([ffmpeg, "-hide_banner", "-f", "lavfi", "-i", f"ddagrab=output_idx={i}",
                             "-frames:v", "1", "-f", "null", "-"], timeout=10)
        m = re.search(r"Video: .*?(\d{3,5})x(\d{3,5})", out)
        if rc != 0 or not m:
            break
        mons.append((i, int(m.group(1)), int(m.group(2))))
    return mons


def probe_encoders(ffmpeg):
    """Return {name: {'ok': bool, 'tenbit': bool}} for encoders that actually work here."""
    order = ["hevc_qsv", "hevc_nvenc", "hevc_amf", "h264_qsv", "h264_nvenc", "h264_amf", "libx265", "libx264"]
    res = {}
    for enc in order:
        base = [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                "color=black:s=1280x720:r=30", "-frames:v", "5"]
        rc, _ = run_quiet(base + ["-pix_fmt", "nv12" if "264" in enc or "265" not in enc else "yuv420p",
                                  "-c:v", enc, "-f", "null", "-"])
        if rc != 0 and enc.startswith("lib"):
            rc, _ = run_quiet(base + ["-pix_fmt", "yuv420p", "-c:v", enc, "-f", "null", "-"])
        if rc != 0:
            continue
        tenbit = False
        if enc.startswith("hevc") or enc == "libx265":
            pf = "yuv420p10le" if enc == "libx265" else "p010le"
            rc10, _ = run_quiet(base + ["-pix_fmt", pf, "-c:v", enc, "-profile:v", "main10", "-f", "null", "-"])
            tenbit = rc10 == 0
        res[enc] = {"tenbit": tenbit}
    return res


def pick_encoder(encoders, codec, hdr):
    want = ["hevc_qsv", "hevc_nvenc", "hevc_amf", "libx265"] if codec.startswith("HEVC") else \
           ["h264_qsv", "h264_nvenc", "h264_amf", "libx264"]
    for e in want:
        if e in encoders and (not hdr or encoders[e]["tenbit"]):
            return e
    return None


def fit_size(sw, sh, box):
    if box is None:
        w, h = sw, sh
    else:
        s = min(box[0] / sw, box[1] / sh)
        w, h = sw * s, sh * s
    return max(2, int(round(w / 2)) * 2), max(2, int(round(h / 2)) * 2)


def build_ffmpeg_cmd(ffmpeg, cfg, enc, src, audio_fmt, mode, direct_audio_port=None, hls=False):
    """mode: 'gpu' keeps frames on the GPU (fast); 'cpu' converts on the CPU (compatible).
    With direct_audio_port: raw video on stdout + ADTS audio to that port; with hls=True as well, the same
    encode is also written as HLS (for Google Cast) through the tee muxer."""
    fps, seg, hdr = int(cfg["fps"]), LATENCY[cfg["latency"]], bool(cfg["hdr"])
    direct = direct_audio_port is not None
    if direct:
        seg = 1  # one key frame per second so the TV can recover quickly
    W, H = fit_size(src[1], src[2], RESOLUTIONS[cfg["res"]])
    grab = (f"ddagrab=output_idx={src[0]}:framerate={fps}:draw_mouse={1 if cfg['cursor'] else 0}"
            f":output_fmt={'10bit' if hdr else '8bit'}")
    if mode == "gpu" and enc.endswith("_qsv"):
        vf = f"hwmap=derive_device=qsv,format=qsv,vpp_qsv=w={W}:h={H}:format=nv12:out_range=tv:out_color_matrix=bt709"
    elif mode == "gpu":
        vf = None  # NVENC / AMF take the D3D11 desktop texture directly (native size, SDR only)
    else:
        matrix = "bt2020" if hdr else "bt709"
        vf = (f"hwdownload,format={'x2bgr10' if hdr else 'bgra'},"
              f"scale={W}:{H}:flags=bicubic:out_color_matrix={matrix}:out_range=tv,"
              f"format={'p010le' if hdr else 'nv12'}")
        if enc == "libx265" and hdr:
            vf = vf.replace("p010le", "yuv420p10le")
        elif enc.startswith("lib"):
            vf = vf.replace("nv12", "yuv420p")

    tags = ("setparams=range=tv:color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc" if hdr else
            "setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709")
    vf = f"{vf},{tags}" if vf else None
    rate, ch = audio_fmt
    vb = int(cfg["vbit"])
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-stats", "-stats_period", "1", "-y",
           "-f", "lavfi", "-i", grab]
    off = int(cfg.get("av_offset_ms", 0) or 0)
    if off:
        cmd += ["-itsoffset", f"{off / 1000:.3f}"]
    cmd += ["-f", "s16le", "-ar", str(rate), "-ch_layout", {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}.get(ch, f"{ch}c"), "-i", "pipe:0"]
    inputs_end = len(cmd)
    if vf:
        cmd += ["-vf", vf]
    cmd += ["-c:v", enc, "-b:v", f"{vb}M", "-maxrate", f"{int(vb * 1.5)}M", "-bufsize", f"{vb * 2}M",
            "-g", str(fps * seg), "-force_key_frames", f"expr:gte(t,n_forced*{seg})"]
    if enc.endswith("_qsv"):
        cmd += ["-preset", "veryfast", "-async_depth", "4", "-forced_idr", "1", "-bf", "0"]
    elif enc.endswith("_nvenc"):
        cmd += ["-preset", "p4", "-tune", "ll", "-rc", "vbr", "-forced-idr", "1"]
    elif enc.endswith("_amf"):
        cmd += ["-usage", "lowlatency", "-quality", "speed", "-rc", "vbr_peak"]
    else:
        cmd += ["-preset", "veryfast", "-tune", "zerolatency"]
    if hdr:
        cmd += ["-profile:v", "main10", "-color_primaries", "bt2020", "-color_trc", "smpte2084",
                "-colorspace", "bt2020nc", "-color_range", "tv"]
        if enc == "libx265":
            cmd += ["-x265-params", "hdr10=1:repeat-headers=1:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc"]
    else:
        cmd += ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv"]
        if "264" in enc:
            cmd += ["-profile:v", "high"]
    hevc = "hevc" in enc or enc == "libx265"
    if hevc and (hls or not direct):
        cmd += ["-tag:v", "hvc1"]
    vopts = cmd[inputs_end:] + ["-threads", "0"]
    del cmd[inputs_end:]
    cmd[1:1] = ["-filter_threads", str(max(2, (os.cpu_count() or 4) - 2))]
    aopts = ["-af", "aresample=async=1000", "-c:a", "aac", "-b:a", f"{int(cfg['abit'])}k", "-ar", "48000", "-ac", "2"]
    hls_opts = (f"hls_time={seg}:hls_list_size=10:hls_delete_threshold=10:"
                "hls_flags=delete_segments+independent_segments+omit_endlist:hls_segment_type=fmp4:"
                "hls_fmp4_init_filename=init.mp4:hls_segment_filename=seg_%05d.m4s")
    raw = "hevc" if hevc else "h264"
    if not direct:
        cmd += ["-map", "0:v", "-map", "1:a"] + vopts + aopts + ["-f", "hls"] + \
               [x for kv in hls_opts.split(":") for x in ("-" + kv.split("=", 1)[0], kv.split("=", 1)[1])] + ["stream.m3u8"]
    elif hls:
        cmd += ["-map", "0:v", "-map", "1:a"] + vopts + aopts + ["-f", "tee",
                f"[select=v:f={raw}:bsfs/v={raw}_metadata=aud=insert]pipe\\:1|"
                f"[select=a:f=adts]tcp\\://127.0.0.1\\:{direct_audio_port}|"
                f"[f=hls:{hls_opts}]stream.m3u8"]
    else:
        cmd += ["-map", "0:v"] + vopts + [
            "-bsf:v", f"{raw}_metadata=aud=insert", "-flush_packets", "1", "-f", raw, "pipe:1",
            "-map", "1:a"] + aopts + ["-flush_packets", "1", "-f", "adts", f"tcp://127.0.0.1:{direct_audio_port}"]
    return cmd, (W, H)


# --------------------------------------------------------------------------- Windows HDR state

def windows_hdr_states():
    """Return a list of booleans (one per active display path): is Windows HDR switched on?"""
    try:
        user32 = ctypes.windll.user32
        n_paths, n_modes = ctypes.c_uint32(), ctypes.c_uint32()
        QDC_ONLY_ACTIVE_PATHS = 2
        if user32.GetDisplayConfigBufferSizes(QDC_ONLY_ACTIVE_PATHS, ctypes.byref(n_paths), ctypes.byref(n_modes)):
            return []
        paths = (ctypes.c_byte * (72 * n_paths.value))()
        modes = (ctypes.c_byte * (64 * n_modes.value))()
        if user32.QueryDisplayConfig(QDC_ONLY_ACTIVE_PATHS, ctypes.byref(n_paths), paths,
                                     ctypes.byref(n_modes), modes, None):
            return []
        raw = bytes(paths)
        states = []
        for i in range(n_paths.value):
            low, high, tid = struct.unpack_from("<IiI", raw, i * 72 + 20)
            # DISPLAYCONFIG_GET_ADVANCED_COLOR_INFO = 9; header(20) + value + encoding + bpc = 32 bytes
            buf = (ctypes.c_byte * 32)()
            struct.pack_into("<IIIiI", buf, 0, 9, 32, low, high, tid)
            if user32.DisplayConfigGetDeviceInfo(buf) == 0:
                value = struct.unpack_from("<I", bytes(buf), 20)[0]
                states.append(bool(value & 0x2))  # advancedColorEnabled
            else:
                states.append(False)
        return states
    except Exception as e:  # noqa: BLE001
        log(f"HDR query failed: {e}")
        return []


# --------------------------------------------------------------------------- System audio

class AudioPump(threading.Thread):
    """Captures whatever the PC is playing (WASAPI loopback) and feeds raw PCM to FFmpeg.
    Fills silence when nothing is playing, so the video never stalls."""

    def __init__(self):
        super().__init__(daemon=True)
        import pyaudiowpatch as pyaudio
        self.pa_mod = pyaudio
        self.pa = pyaudio.PyAudio()
        wasapi = self.pa.get_host_api_info_by_type(pyaudio.paWASAPI)
        spk = self.pa.get_device_info_by_index(wasapi["defaultOutputDevice"])
        if not spk.get("isLoopbackDevice"):
            for lb in self.pa.get_loopback_device_info_generator():
                if spk["name"] in lb["name"]:
                    spk = lb
                    break
            else:
                raise RuntimeError("No loopback device found for the default speakers.")
        self.device = spk
        self.rate = int(spk["defaultSampleRate"])
        self.channels = max(1, int(spk["maxInputChannels"]))
        self.out = None
        self.stop_evt = threading.Event()

    @property
    def fmt(self):
        return self.rate, self.channels

    def run(self):
        pa = self.pa_mod
        stream = self.pa.open(format=pa.paInt16, channels=self.channels, rate=self.rate, input=True,
                              input_device_index=self.device["index"], frames_per_buffer=480)
        frame_bytes = 2 * self.channels
        start = time.perf_counter()
        written = 0
        try:
            while not self.stop_evt.is_set():
                avail = stream.get_read_available()
                if avail > 0:
                    data = stream.read(avail, exception_on_overflow=False)
                    # drop backlog (e.g. while FFmpeg was still starting) to keep A/V in sync
                    if avail > self.rate // 5:
                        data = data[-(self.rate // 20) * frame_bytes:]
                        start = time.perf_counter() - (written + len(data) // frame_bytes) / self.rate
                    self.out.write(data)
                    written += len(data) // frame_bytes
                else:
                    due = int((time.perf_counter() - start) * self.rate)
                    lag = due - written
                    if lag > self.rate * 0.03:
                        self.out.write(b"\x00" * (lag * frame_bytes))
                        written += lag
                    time.sleep(0.004)
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                stream.stop_stream()
                stream.close()
            except Exception:  # noqa: BLE001
                pass
            self.pa.terminate()

    def stop(self):
        self.stop_evt.set()


# --------------------------------------------------------------------------- LAN web server

def read_shared(path):
    """Read a file without blocking FFmpeg from replacing it (FILE_SHARE_DELETE on Windows)."""
    k32 = ctypes.windll.kernel32
    k32.CreateFileW.restype = ctypes.c_void_p
    h = k32.CreateFileW(path, 0x80000000, 7, None, 3, 0x80, None)  # GENERIC_READ, share all, OPEN_EXISTING
    if h in (None, ctypes.c_void_p(-1).value):
        return None
    try:
        chunks, buf, n = [], ctypes.create_string_buffer(65536), ctypes.c_uint32()
        while k32.ReadFile(ctypes.c_void_p(h), buf, 65536, ctypes.byref(n), None) and n.value:
            chunks.append(buf.raw[:n.value])
        return b"".join(chunks)
    finally:
        k32.CloseHandle(ctypes.c_void_p(h))


class StreamHandler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map,
                      ".m3u8": "application/vnd.apple.mpegurl", ".m4s": "video/iso.segment",
                      ".mp4": "video/mp4"}

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Cache-Control", "no-cache" if self.path.endswith(".m3u8") else "max-age=60")
        super().end_headers()

    def do_GET(self):
        if self.path.split("?")[0].endswith(".m3u8"):
            # Serve the live playlist with a start hint so the TV joins near the live edge
            body = read_shared(os.path.join(self.directory, "stream.m3u8"))
            if body is None:
                self.send_error(404)
                return
            seg = re.search(rb"#EXT-X-TARGETDURATION:(\d+)", body)
            offset = 3 * int(seg.group(1)) if seg else 3
            body = body.replace(b"#EXT-X-MAP", b"#EXT-X-START:TIME-OFFSET=-%d,PRECISE=YES\n#EXT-X-MAP" % offset, 1)
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()

    def do_OPTIONS(self):
        self.send_response(204)
        self.end_headers()

    def log_message(self, fmt, *args):
        if os.environ.get("MULTICAST_DEBUG"):
            log("http " + self.client_address[0] + " " + (fmt % args))


class StreamServer:
    def __init__(self, port):
        self.dir = tempfile.mkdtemp(prefix="multicast_")
        handler = partial(StreamHandler, directory=self.dir)
        try:
            self.httpd = http.server.ThreadingHTTPServer(("0.0.0.0", port), handler)
        except OSError:
            self.httpd = http.server.ThreadingHTTPServer(("0.0.0.0", 0), handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def reset_dir(self):
        for f in os.listdir(self.dir):
            try:
                os.remove(os.path.join(self.dir, f))
            except OSError:
                pass

    def close(self):
        self.httpd.shutdown()
        shutil.rmtree(self.dir, ignore_errors=True)


def local_ip_for(host):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 8009))
        return s.getsockname()[0]
    finally:
        s.close()


# --------------------------------------------------------------------------- Casting session


# --------------------------------------------------------------------------- one screen -> many screens

class CastJob:
    """Encodes one PC screen once and sends it to every chosen screen:
    MultiCast / StormCast receivers directly (<1 s delay) and Google Cast TVs over HLS (3-5 s)."""

    _ids = iter(range(1, 10 ** 6))

    def __init__(self, events, cfg, src, ffmpeg, encoders, directs, casts, name):
        self.id = next(self._ids)
        self.events = events          # queue: (kind, value) for the GUI
        self.cfg, self.src, self.ffmpeg, self.encoders = cfg, src, ffmpeg, encoders
        self.directs, self.casts, self.name = list(directs), list(casts), name
        self.proc = self.audio = self.server = self.sender = None
        self.stopped = threading.Event()
        self.last_error = ""
        self.summary = ""
        self.url = None
        self.playing_casts = []
        self.fps_now = None
        self.control_server = self.control_code = None

    def ev(self, kind, value=""):
        self.events.put((kind, (self.id, value)))

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    # ---- choosing codec / size for every screen at once
    def _plan(self):
        cfg = self.cfg
        hdr = bool(cfg["hdr"])
        codec = "HEVC (H.265)" if hdr else cfg["codec"]
        if any(not d.get("hevc", True) for d in self.directs):   # one screen can't play HEVC: everyone gets H.264
            codec, hdr = "H.264", False
        enc = pick_encoder(self.encoders, codec, hdr)
        if not enc:
            raise RuntimeError(f"No working {codec}{' 10-bit' if hdr else ''} encoder was found on this PC.")
        return enc, hdr

    def _run(self):
        try:
            enc, hdr = self._plan()
            cfg = dict(self.cfg, hdr=hdr)
            W, H = fit_size(self.src[1], self.src[2], RESOLUTIONS[cfg["res"]])
            modes = ["gpu", "cpu"]
            if hdr or (not enc.endswith("_qsv") and ((W, H) != (self.src[1], self.src[2]) or enc.startswith("lib"))):
                modes = ["cpu"]
            want_hls = bool(self.casts)
            if want_hls:
                self.server = StreamServer(int(cfg.get("port", 8765)))
            first = b""
            for i, mode in enumerate(modes):
                self.ev("status", f"Starting the encoder ({enc}, {mode.upper()})…")
                self.sender = netcast.FanOutSender("hevc" if ("hevc" in enc or enc == "libx265") else "h264", (W, H),
                                                   int(cfg["fps"]), self.name, self._sender_event)
                self.audio = AudioPump()
                cmd, _ = build_ffmpeg_cmd(self.ffmpeg, cfg, enc, self.src, self.audio.fmt, mode,
                                          direct_audio_port=self.sender.audio_port, hls=want_hls)
                log("ffmpeg: " + subprocess.list2cmdline(cmd))
                if self.server:
                    self.server.reset_dir()
                self.proc = subprocess.Popen(cmd, cwd=self.server.dir if self.server else None, stdin=subprocess.PIPE,
                                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                                             creationflags=CREATE_NO_WINDOW)
                self.audio.out = self.proc.stdin
                self.audio.start()
                threading.Thread(target=self._read_stats, args=(self.proc,), daemon=True).start()
                threading.Thread(target=self.sender.audio_loop, daemon=True).start()
                first = self.proc.stdout.read(1)
                if first:
                    break
                self._kill_pipeline()
                if i == len(modes) - 1 or self.stopped.is_set():
                    raise RuntimeError("The encoder could not start.\n\n" + self.last_error)
            self.summary = f"{W}x{H} {'HDR10' if hdr else 'SDR'} {cfg['fps']} fps · {enc} · {cfg['vbit']} Mbps"

            # connect every direct screen (in parallel, so one slow device doesn't hold up the rest)
            def connect(dev):
                try:
                    self.sender.add_target(dev)
                except OSError:
                    self.ev("warn", f"{dev.get('name', dev['host'])} is not receiving. Open MultiCast on it "
                                    f"(or StormCast) so it is ready to receive.")
            ts = [threading.Thread(target=connect, args=(d,), daemon=True) for d in self.directs]
            for t in ts:
                t.start()
            for t in ts:
                t.join(8)
            if want_hls:
                threading.Thread(target=self._start_casts, daemon=True).start()
            elif not self.sender.names():
                raise RuntimeError("None of the chosen screens is receiving. Open MultiCast on them first.")
            self.ev("started", self.summary)

            class Prefixed:
                def __init__(self, first_bytes, f):
                    self.first, self.f = first_bytes, f
                def read(self, n):
                    if self.first:
                        b, self.first = self.first, b""
                        return b
                    return self.f.read(n)
            self.sender.feed_video(Prefixed(first, self.proc.stdout))
            if not self.stopped.is_set():
                raise RuntimeError("The encoder stopped unexpectedly.\n\n" + self.last_error)
        except Exception as e:  # noqa: BLE001
            log(f"job {self.id} error: {e!r}")
            if not self.stopped.is_set():
                self.ev("error", str(e))
        finally:
            self._kill_pipeline()
            if self.sender:
                self.sender.stop()

    def _start_casts(self):
        """Wait for the first HLS segments, then tell every Google Cast TV to play them."""
        m3u8 = os.path.join(self.server.dir, "stream.m3u8")
        t0 = time.time()
        while time.time() - t0 < 25 and not self.stopped.is_set():
            body = read_shared(m3u8)
            if body and body.count(b"#EXTINF") >= 3:
                break
            time.sleep(0.2)
        for cast in list(self.casts):
            threading.Thread(target=self._play_on, args=(cast,), daemon=True).start()

    def _play_on(self, cast):
        try:
            cast.wait(timeout=15)
            url = f"http://{local_ip_for(cast.cast_info.host)}:{self.server.port}/stream.m3u8"
            mc = cast.media_controller
            kw = dict(title=f"PC screen · {self.summary}", stream_type="LIVE", autoplay=True)
            try:
                mc.play_media(url, "application/vnd.apple.mpegurl",
                              media_info={"hlsSegmentFormat": "fmp4", "hlsVideoSegmentFormat": "fmp4"}, **kw)
            except TypeError:
                mc.play_media(url, "application/vnd.apple.mpegurl", **kw)
            mc.block_until_active(timeout=20)
            self.playing_casts.append(cast)
            self.ev("joined", cast.name)
        except Exception as e:  # noqa: BLE001
            log(f"cast to {getattr(cast, 'name', '?')} failed: {e!r}")
            self.ev("warn", f"Google Cast to {getattr(cast, 'name', 'the TV')} failed: {e}")

    def _sender_event(self, kind, name):
        if kind == "empty":
            if not self.casts and not self.stopped.is_set():
                self.ev("empty", "")
        else:
            self.ev(kind, name)

    # ---- changing screens while casting
    def add_direct(self, dev):
        if self.sender:
            self.sender.add_target(dev)
            self.directs.append(dev)

    def add_cast(self, cast):
        if not self.server:
            raise RuntimeError("Google Cast TVs can only join a cast that started with one. "
                               "Stop and start again with the TV chosen.")
        self.casts.append(cast)
        threading.Thread(target=self._play_on, args=(cast,), daemon=True).start()

    def screens(self):
        names = self.sender.names() if self.sender else []
        return names + [c.name for c in self.playing_casts]

    # ---- remote control: let the receiving PCs use their mouse and keyboard on this screen
    def allow_control(self, server):
        """Returns the 6-digit code receivers must type. Raises OSError if casting hasn't started yet."""
        import remote
        if not self.sender:
            raise OSError("Wait until casting has started.")
        sender = self.sender
        self.control_server = server
        self.control_code = server.allow(sender.stream_id, remote.monitor_rect(self.src), sender.hosts,
                                         lambda kind, text: self.ev(kind, text))
        return self.control_code

    def revoke_control(self):
        server = getattr(self, "control_server", None)
        if server and self.sender:
            server.revoke(self.sender.stream_id)
        self.control_code = None

    def controllers(self):
        server = getattr(self, "control_server", None)
        if not server or not self.sender or not getattr(self, "control_code", None):
            return []
        return server.controllers(self.sender.stream_id)

    # ---- process handling
    def _read_stats(self, proc):
        buf = b""
        mark = None
        while True:
            chunk = proc.stderr.read(256)
            if not chunk:
                break
            buf += chunk
            parts = re.split(rb"[\r\n]", buf)
            buf = parts.pop()
            for p in parts:
                line = p.decode("utf-8", "replace").strip()
                if not line:
                    continue
                if line.startswith("frame=") or ("fps=" in line and "bitrate=" in line):
                    m = re.search(r"frame=\s*(\d+)", line)
                    if m:
                        now, n = time.time(), int(m.group(1))
                        if mark and now - mark[0] >= 0.9:
                            self.fps_now = (n - mark[1]) / (now - mark[0])
                            mark = (now, n)
                        elif not mark:
                            mark = (now, n)
                else:
                    self.last_error = (self.last_error + "\n" + line)[-1500:]
                    log("ffmpeg> " + line)

    def _kill_pipeline(self):
        if self.audio:
            self.audio.stop()
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def stop(self):
        self.stopped.set()
        self.revoke_control()
        for c in self.playing_casts:
            try:
                c.quit_app()
            except Exception:  # noqa: BLE001
                pass
        if self.sender:
            self.sender.stop()
        self._kill_pipeline()
        if self.server:
            self.server.close()
