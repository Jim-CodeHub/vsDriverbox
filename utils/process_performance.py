"""Process-local Windows HighQoS for Box image computation.

Normal priority/affinity and all image operations are unchanged. Unsupported
platforms or a failed request continue normally and report the result.
"""
import os

_cached = None


def _set_windows_high_qos():
    import ctypes
    from ctypes import wintypes

    class PowerState(ctypes.Structure):
        _fields_ = [('Version', wintypes.DWORD), ('ControlMask', wintypes.DWORD),
                    ('StateMask', wintypes.DWORD)]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                             ctypes.c_void_p, wintypes.DWORD]
    kernel.SetProcessInformation.restype = wintypes.BOOL
    state = PowerState(1, 1, 0)
    ok = bool(kernel.SetProcessInformation(kernel.GetCurrentProcess(), 4,
                                           ctypes.byref(state), ctypes.sizeof(state)))
    return {'applied': ok, 'winerror': 0 if ok else ctypes.get_last_error()}


def configure_process_performance():
    global _cached
    enabled = os.environ.get('BOX_PROCESS_HIGH_QOS', '1').strip().lower() not in ('0', 'false', 'off')
    key = (os.getpid(), enabled)
    if _cached is not None and _cached[0] == key:
        return dict(_cached[1])
    result = {'requested': 'high' if enabled else 'system_default', 'applied': False}
    if enabled and os.name == 'nt':
        try:
            result.update(_set_windows_high_qos())
        except Exception as exc:
            result['error'] = type(exc).__name__ + ': ' + str(exc)
    elif enabled:
        result['unsupported_platform'] = os.name
    _cached = (key, result)
    return dict(result)
