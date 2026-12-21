"""
Builds every MultiCast icon from one drawing:
  assets/multicast-icon.svg, assets/multicast-banner.svg      (README, source art)
  assets/multicast.png, assets/multicast.ico                  (Windows app)
  android/.../drawable/ic_launcher*.xml                       (Android vector + adaptive icon)
  android/.../drawable-xhdpi/banner.png                       (Android TV launcher banner)

PNG files are rendered with headless Microsoft Edge or Chrome, so no Python packages are needed.
Run:  python tools/make_icons.py
"""
import os
import struct
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RES = os.path.join(ROOT, "android", "app", "src", "main", "res")

# ----------------------------------------------------------------------------- the drawing
# Each item: (kind, data). kind = "path" | "group". Paths: d, fill, stroke, width, opacity, cap/join.
# Gradients are defined once and written for both SVG and Android vector drawables.

GRADIENTS = {
    "storm": ("radial", dict(cx=54, cy=50, r=72), [(0, "#A5F3FC"), (0.3, "#22D3EE"), (0.68, "#7C3AED"), (1, "#3B0764")]),
    "screen": ("linear", dict(x1=36, y1=33, x2=72, y2=55), [(0, "#0A1440"), (1, "#1D4ED8")]),
    "phone": ("linear", dict(x1=17, y1=44, x2=29, y2=63), [(0, "#0A1440"), (1, "#7C3AED")]),
    "tv": ("linear", dict(x1=79, y1=40, x2=95, y2=50), [(0, "#0A1440"), (1, "#DB2777")]),
    "bolt": ("linear", dict(x1=50, y1=34, x2=58, y2=54), [(0, "#FFF59D"), (1, "#FFAB00")]),
}


def rrect(x, y, w, h, r):
    return (f"M{x + r},{y} H{x + w - r} A{r},{r} 0 0 1 {x + w},{y + r} V{y + h - r} "
            f"A{r},{r} 0 0 1 {x + w - r},{y + h} H{x + r} A{r},{r} 0 0 1 {x},{y + h - r} "
            f"V{y + r} A{r},{r} 0 0 1 {x + r},{y} Z")


def circle(cx, cy, r):
    return f"M{cx - r},{cy} A{r},{r} 0 1 0 {cx + r},{cy} A{r},{r} 0 1 0 {cx - r},{cy} Z"


def P(d, fill=None, stroke=None, width=0, opacity=1.0, cap=None, join=None):
    return ("path", dict(d=d, fill=fill, stroke=stroke, width=width, opacity=opacity, cap=cap, join=join))


SWIRL = "#1E1B4B"
BACKGROUND = [
    P(rrect(0, 0, 108, 108, 0.01), fill="url(storm)"),
    P("M14,46 A40,40 0 0 1 70,12", stroke=SWIRL, width=3, opacity=0.4, cap="round"),
    P("M94,62 A40,40 0 0 1 38,96", stroke=SWIRL, width=3, opacity=0.4, cap="round"),
    P("M20,30 A46,46 0 0 1 88,22", stroke=SWIRL, width=2, opacity=0.4, cap="round"),
    P("M88,78 A46,46 0 0 1 20,86", stroke=SWIRL, width=2, opacity=0.4, cap="round"),
    P("M10,66 A44,44 0 0 1 12,40", stroke=SWIRL, width=2.4, opacity=0.4, cap="round"),
    P("M98,42 A44,44 0 0 1 96,68", stroke=SWIRL, width=2.4, opacity=0.4, cap="round"),
] + [P(d, fill="#FFE57F", stroke="#4C1D95", width=0.6, join="round") for d in (
    "M27,14 L36,14 L31,23 L37,23 L24,40 L27,27 L21,27 Z",
    "M84,16 L76,16 L80,24 L74,24 L86,38 L83,27 L89,27 Z",
    "M22,74 L29,74 L26,81 L31,81 L20,96 L22,85 L17,85 Z",
    "M86,74 L79,74 L82,81 L77,81 L88,95 L86,85 L91,85 Z")]

FRAME, EDGE = "#1C1F2E", "#0B0D16"
FOREGROUND = [
    # cast waves from the monitor to the phone and the TV
    P("M33,44 A8,8 0 0 0 33,56", stroke="#E0F2FE", width=1.6, cap="round"),
    P("M75,44 A8,8 0 0 1 75,56", stroke="#E0F2FE", width=1.6, cap="round"),
    # monitor (centre)
    P("M49.5,60 L58.5,60 L60.5,68 L47.5,68 Z", fill="#2B2F45"),
    P(rrect(42, 67.5, 24, 4, 2), fill=FRAME),
    P(rrect(33, 30, 42, 31, 3.5), fill=FRAME, stroke=EDGE, width=1),
    P(rrect(36, 33, 36, 24.5, 1.4), fill="url(screen)"),
    P("M56,35 L48,46.5 L53.5,46.5 L50.5,55.5 L60,43 L54.5,43 L58,35 Z", fill="url(bolt)", stroke="#7C2D12",
      width=0.6, join="round"),
    # phone (left)
    P(rrect(13, 39, 16, 28, 3), fill=FRAME, stroke=EDGE, width=1),
    P(rrect(15, 42.5, 12, 21, 1.2), fill="url(phone)"),
    P(rrect(18.5, 40.4, 5, 1, 0.5), fill="#4B5563"),
    P("M18,52 L24,52 M18,55.5 L22,55.5", stroke="#C4B5FD", width=1, cap="round"),
    # TV (right)
    P("M82,57 L80,62 M92,57 L94,62", stroke=FRAME, width=1.8, cap="round"),
    P(rrect(76, 39, 22, 18.5, 2.5), fill=FRAME, stroke=EDGE, width=1),
    P(rrect(78, 41, 18, 14.5, 1), fill="url(tv)"),
    P("M81,51 L85,47 L88,50 L93,45", stroke="#FBCFE8", width=1, cap="round", join="round"),
]


# ----------------------------------------------------------------------------- SVG writer
def _svg_color(c):
    if c and c.startswith("#") and len(c) == 9:  # #AARRGGBB -> rgba
        a = int(c[1:3], 16) / 255
        return f"#{c[3:]}", a
    return c, 1.0


def svg_defs():
    out = ["<defs>"]
    for gid, (kind, g, stops) in GRADIENTS.items():
        attrs = " ".join(f'{k}="{v}"' for k, v in g.items())
        tag = "radialGradient" if kind == "radial" else "linearGradient"
        out.append(f'<{tag} id="{gid}" {attrs} gradientUnits="userSpaceOnUse">')
        for off, col in stops:
            c, a = _svg_color(col)
            out.append(f'<stop offset="{off}" stop-color="{c}" stop-opacity="{a:.3f}"/>')
        out.append(f"</{tag}>")
    out.append("</defs>")
    return "\n".join(out)


def svg_items(items):
    out = []
    for kind, p in items:
        if kind == "group":
            (px, py), (tx, ty) = p["pivot"], p["translate"]
            out.append(f'<g transform="translate({px + tx} {py + ty}) scale({p["scale"]}) rotate({p["rotation"]}) '
                       f'translate({-px} {-py})">')
            out.append(svg_items(p["items"]))
            out.append("</g>")
            continue
        fill = p["fill"] or "none"
        if fill.startswith("url("):
            fill = f"url(#{fill[4:-1]})"
        a = [f'd="{p["d"]}"', f'fill="{fill}"']
        if p["stroke"]:
            a += [f'stroke="{p["stroke"]}"', f'stroke-width="{p["width"]}"']
        if p["opacity"] != 1:
            a.append(f'opacity="{p["opacity"]}"')
        if p["cap"]:
            a.append(f'stroke-linecap="{p["cap"]}"')
        if p["join"]:
            a.append(f'stroke-linejoin="{p["join"]}"')
        out.append(f"<path {' '.join(a)}/>")
    return "\n".join(out)


def icon_svg(size=512):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 108 108" width="{size}" height="{size}">\n'
            f"{svg_defs()}\n{svg_items(BACKGROUND)}\n{svg_items(FOREGROUND)}\n</svg>\n")


def banner_svg(w=320, h=180):
    # icon on the left, name on the right, over the same storm
    return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 180" width="{w}" height="{h}">
{svg_defs().replace('id="storm" cx="54" cy="50" r="72"', 'id="storm" cx="120" cy="90" r="230"')}
<rect width="320" height="180" fill="url(#storm)"/>
<g transform="translate(0 36) scale(1)"><g opacity="0.55" fill="none" stroke="{SWIRL}" stroke-linecap="round">
<path d="M120,30 A150,150 0 0 1 310,12" stroke-width="5"/><path d="M200,130 A150,150 0 0 1 20,140" stroke-width="5"/></g></g>
<g transform="translate(14 36) scale(1)">
<svg viewBox="0 0 108 108" width="108" height="108">{svg_items(BACKGROUND[1:])}{svg_items(FOREGROUND)}</svg></g>
<text x="124" y="100" font-family="Segoe UI, Arial, sans-serif" font-weight="800" font-size="35" fill="#FFFFFF">Multi<tspan fill="#FFD600">Cast</tspan></text>
<text x="126" y="124" font-family="Segoe UI, Arial, sans-serif" font-weight="600" font-size="13.5" fill="#E0F2FE">Many screens, one Wi-Fi</text>
</svg>
'''


# ----------------------------------------------------------------------------- Android vector writer
def _vd_color(c):
    return c


def vd_gradient(gid):
    kind, g, stops = GRADIENTS[gid]
    if kind == "radial":
        head = (f'<gradient android:type="radial" android:centerX="{g["cx"]}" android:centerY="{g["cy"]}" '
                f'android:gradientRadius="{g["r"]}">')
    else:
        head = (f'<gradient android:type="linear" android:startX="{g["x1"]}" android:startY="{g["y1"]}" '
                f'android:endX="{g["x2"]}" android:endY="{g["y2"]}">')
    items = "".join(f'<item android:offset="{o}" android:color="{_vd_color(c)}"/>' for o, c in stops)
    return f"{head}{items}</gradient>"


def vd_items(items, indent="    "):
    out = []
    for kind, p in items:
        if kind == "group":
            (px, py), (tx, ty) = p["pivot"], p["translate"]
            out.append(f'{indent}<group android:pivotX="{px}" android:pivotY="{py}" android:rotation="{p["rotation"]}" '
                       f'android:scaleX="{p["scale"]}" android:scaleY="{p["scale"]}" '
                       f'android:translateX="{tx}" android:translateY="{ty}">')
            out.append(vd_items(p["items"], indent + "    "))
            out.append(f"{indent}</group>")
            continue
        a = [f'android:pathData="{p["d"]}"']
        inner = ""
        if p["fill"] and p["fill"].startswith("url("):
            inner += f'<aapt:attr name="android:fillColor">{vd_gradient(p["fill"][4:-1])}</aapt:attr>'
        elif p["fill"]:
            a.append(f'android:fillColor="{p["fill"]}"')
        if p["stroke"]:
            a += [f'android:strokeColor="{p["stroke"]}"', f'android:strokeWidth="{p["width"]}"']
        if p["opacity"] != 1:
            a += [f'android:fillAlpha="{p["opacity"]}"', f'android:strokeAlpha="{p["opacity"]}"']
        if p["cap"]:
            a.append(f'android:strokeLineCap="{p["cap"]}"')
        if p["join"]:
            a.append(f'android:strokeLineJoin="{p["join"]}"')
        attrs = " ".join(a)
        out.append(f"{indent}<path {attrs}>{inner}</path>" if inner else f"{indent}<path {attrs}/>")
    return "\n".join(out)


def vector(items, wrap_scale=None):
    body = vd_items(items)
    if wrap_scale:
        body = (f'    <group android:pivotX="54" android:pivotY="54" android:scaleX="{wrap_scale}" '
                f'android:scaleY="{wrap_scale}">\n{vd_items(items, "        ")}\n    </group>')
    return ('<?xml version="1.0" encoding="utf-8"?>\n'
            '<!-- Generated by tools/make_icons.py - edit the drawing there. -->\n'
            '<vector xmlns:android="http://schemas.android.com/apk/res/android"\n'
            '    xmlns:aapt="http://schemas.android.com/aapt"\n'
            '    android:width="108dp" android:height="108dp"\n'
            '    android:viewportWidth="108" android:viewportHeight="108">\n'
            f"{body}\n</vector>\n")


ADAPTIVE = ('<?xml version="1.0" encoding="utf-8"?>\n'
            '<adaptive-icon xmlns:android="http://schemas.android.com/apk/res/android">\n'
            '    <background android:drawable="@drawable/ic_launcher_background"/>\n'
            '    <foreground android:drawable="@drawable/ic_launcher_foreground"/>\n'
            '</adaptive-icon>\n')


# ----------------------------------------------------------------------------- PNG / ICO
def find_browser():
    for p in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Google\Chrome\Application\chrome.exe"):
        if os.path.isfile(p):
            return p
    return None


def render_png(svg_text, w, h, out_png):
    browser = find_browser()
    if not browser:
        print("  (no Edge/Chrome found - skipping", os.path.basename(out_png), ")")
        return False
    if os.path.exists(out_png):
        os.remove(out_png)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        src = os.path.join(tmp, "art.html")
        with open(src, "w", encoding="utf-8") as f:
            f.write("<html><body style='margin:0;background:transparent'>" + svg_text + "</body></html>")
        subprocess.run([browser, "--headless=new", "--disable-gpu", "--hide-scrollbars",
                        f"--user-data-dir={os.path.join(tmp, 'profile')}", "--default-background-color=00000000",
                        f"--window-size={w},{h}", f"--screenshot={out_png}", "file:///" + src.replace("\\", "/")],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        for _ in range(100):  # the browser may finish writing after its launcher exits
            if os.path.isfile(out_png) and os.path.getsize(out_png) > 0:
                time.sleep(0.3)
                return True
            time.sleep(0.2)
    return False


def write_ico(pngs, out_ico):
    """ICO with embedded PNG images (Windows Vista+)."""
    data = [open(p, "rb").read() for _, p in pngs]
    header = struct.pack("<HHH", 0, 1, len(pngs))
    offset = 6 + 16 * len(pngs)
    entries = b""
    for (size, _), blob in zip(pngs, data):
        s = 0 if size >= 256 else size
        entries += struct.pack("<BBBBHHII", s, s, 0, 0, 1, 32, len(blob), offset)
        offset += len(blob)
    with open(out_ico, "wb") as f:
        f.write(header + entries + b"".join(data))


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    print("  wrote", os.path.relpath(path, ROOT))


def main():
    assets = os.path.join(ROOT, "assets")
    write(os.path.join(assets, "multicast-icon.svg"), icon_svg())
    write(os.path.join(assets, "multicast-banner.svg"), banner_svg())
    # Android: full icon for Android 7.x, adaptive icon (storm behind, screens in front) for 8+
    write(os.path.join(RES, "drawable", "ic_launcher.xml"), vector(BACKGROUND + FOREGROUND))
    write(os.path.join(RES, "drawable", "ic_launcher_background.xml"), vector(BACKGROUND))
    write(os.path.join(RES, "drawable", "ic_launcher_foreground.xml"), vector(FOREGROUND, wrap_scale=0.8))
    write(os.path.join(RES, "drawable-anydpi-v26", "ic_launcher.xml"), ADAPTIVE)
    old = os.path.join(RES, "drawable", "banner.xml")
    if os.path.exists(old):
        os.remove(old)
    banner = os.path.join(RES, "drawable-xhdpi", "banner.png")
    os.makedirs(os.path.dirname(banner), exist_ok=True)
    if render_png(banner_svg(320, 180), 320, 180, banner):
        print("  wrote", os.path.relpath(banner, ROOT))
    # Windows: window/taskbar icon
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        pngs = []
        for s in (16, 24, 32, 48, 64, 128, 256):
            p = os.path.join(tmp, f"i{s}.png")
            if render_png(icon_svg(s), s, s, p):
                pngs.append((s, p))
        if pngs:
            write_ico(pngs, os.path.join(assets, "multicast.ico"))
            print("  wrote assets/multicast.ico")
    if render_png(icon_svg(256), 256, 256, os.path.join(assets, "multicast.png")):
        print("  wrote assets/multicast.png")


if __name__ == "__main__":
    sys.exit(main())
