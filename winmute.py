"""Mute / unmute the default Windows speakers (IAudioEndpointVolume) with plain ctypes - no extra packages."""
import ctypes
from ctypes import POINTER, byref, c_void_p, c_int, c_uint, c_float, HRESULT, Structure
from ctypes import wintypes


class GUID(Structure):
    _fields_ = [("d1", wintypes.DWORD), ("d2", wintypes.WORD), ("d3", wintypes.WORD), ("d4", ctypes.c_ubyte * 8)]

    def __init__(self, s):
        import uuid
        u = uuid.UUID(s)
        super().__init__(u.fields[0], u.fields[1], u.fields[2], (ctypes.c_ubyte * 8)(*u.bytes[8:]))


CLSID_MMDeviceEnumerator = GUID("BCDE0395-E52F-467C-8E3D-C4579291692E")
IID_IMMDeviceEnumerator = GUID("A95664D2-9614-4F35-A746-DE8DB63617E6")
IID_IAudioEndpointVolume = GUID("5CDF2C82-841E-4546-9722-0CF74078229A")
ole32 = ctypes.OleDLL("ole32")


def _call(obj, index, restype, *args, argtypes=()):
    vtbl = ctypes.cast(obj, POINTER(POINTER(c_void_p))).contents
    fn = ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)(vtbl[index])
    return fn(obj, *args)


def _endpoint_volume():
    ole32.CoInitializeEx(None, 0x2)  # apartment threaded; ignore "already initialised"
    enum = c_void_p()
    ole32.CoCreateInstance(byref(CLSID_MMDeviceEnumerator), None, 1, byref(IID_IMMDeviceEnumerator), byref(enum))
    dev = c_void_p()
    # IMMDeviceEnumerator::GetDefaultAudioEndpoint(eRender=0, eMultimedia=1)
    _call(enum, 4, HRESULT, 0, 1, byref(dev), argtypes=(c_int, c_int, POINTER(c_void_p)))
    vol = c_void_p()
    # IMMDevice::Activate(iid, CLSCTX_ALL, NULL, &iface)
    _call(dev, 3, HRESULT, byref(IID_IAudioEndpointVolume), 23, None, byref(vol),
          argtypes=(POINTER(GUID), c_uint, c_void_p, POINTER(c_void_p)))
    return vol


def get_mute():
    v = _endpoint_volume()
    m = wintypes.BOOL()
    _call(v, 15, HRESULT, byref(m), argtypes=(POINTER(wintypes.BOOL),))  # GetMute
    return bool(m.value)


def set_mute(on):
    v = _endpoint_volume()
    _call(v, 14, HRESULT, wintypes.BOOL(on), None, argtypes=(wintypes.BOOL, c_void_p))  # SetMute
