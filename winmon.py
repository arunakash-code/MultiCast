"""
Windows monitor helpers for MultiCast: list monitors (including virtual ones), and move/resize
other programs' windows (the ffplay video windows) onto a monitor or into a grid cell.
"""
import ctypes
from ctypes import wintypes

user32 = ctypes.windll.user32

try:  # real pixel coordinates on high-DPI screens
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:  # noqa: BLE001
    try:
        user32.SetProcessDPIAware()
    except Exception:  # noqa: BLE001
        pass


class _MONITORINFOEX(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD), ("szDevice", wintypes.WCHAR * 32)]


class _DISPLAY_DEVICE(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("DeviceName", wintypes.WCHAR * 32), ("DeviceString", wintypes.WCHAR * 128),
                ("StateFlags", wintypes.DWORD), ("DeviceID", wintypes.WCHAR * 128), ("DeviceKey", wintypes.WCHAR * 128)]


VIRTUAL_HINTS = ("virtual display", "iddsample", "mttvdd", "parsec", "virtual monitor", "spacedesk", "usb mobile monitor")


def _adapter_string(device_name):
    dd = _DISPLAY_DEVICE()
    dd.cb = ctypes.sizeof(dd)
    i = 0
    while user32.EnumDisplayDevicesW(None, i, ctypes.byref(dd), 0):
        if dd.DeviceName == device_name:
            return dd.DeviceString
        i += 1
    return ""


def monitors():
    """[{'x','y','w','h','primary','device','adapter','virtual'}] in Windows' order."""
    out = []
    proc_t = ctypes.WINFUNCTYPE(ctypes.c_int, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)

    def cb(hmon, _hdc, _rc, _lp):
        mi = _MONITORINFOEX()
        mi.cbSize = ctypes.sizeof(mi)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            r = mi.rcMonitor
            adapter = _adapter_string(mi.szDevice)
            out.append(dict(x=r.left, y=r.top, w=r.right - r.left, h=r.bottom - r.top, primary=bool(mi.dwFlags & 1),
                            device=mi.szDevice, adapter=adapter,
                            virtual=any(h in adapter.lower() for h in VIRTUAL_HINTS)))
        return 1

    user32.EnumDisplayMonitors(None, None, proc_t(cb), 0)
    return out


def has_virtual_display_driver():
    """True if a virtual display adapter is installed (even with no virtual screen switched on)."""
    dd = _DISPLAY_DEVICE()
    dd.cb = ctypes.sizeof(dd)
    i = 0
    while user32.EnumDisplayDevicesW(None, i, ctypes.byref(dd), 0):
        if any(h in dd.DeviceString.lower() for h in VIRTUAL_HINTS):
            return True
        i += 1
    return False


def find_window(title):
    return user32.FindWindowW(None, title) or None


HWND_TOP, HWND_TOPMOST, HWND_NOTOPMOST = 0, -1, -2
SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x0010, 0x0040


def place(hwnd, x, y, w, h, topmost=False):
    user32.SetWindowPos(hwnd, HWND_TOPMOST if topmost else HWND_NOTOPMOST, int(x), int(y), int(w), int(h),
                        SWP_NOACTIVATE | SWP_SHOWWINDOW)


def grid_cells(n, x, y, w, h, gap=6):
    """Split a rectangle into n cells, choosing the column count that wastes the least space for 16:9 video."""
    if n <= 0:
        return []
    best = None
    for cols in range(1, n + 1):
        rows = -(-n // cols)
        cw, ch = (w - gap * (cols - 1)) / cols, (h - gap * (rows - 1)) / rows
        vid = min(cw, ch * 16 / 9) * min(ch, cw * 9 / 16)
        if best is None or vid > best[0]:
            best = (vid, cols, rows, cw, ch)
    _, cols, rows, cw, ch = best
    cells = []
    for i in range(n):
        r, c = divmod(i, cols)
        cells.append((x + c * (cw + gap), y + r * (ch + gap), cw, ch))
    return cells
