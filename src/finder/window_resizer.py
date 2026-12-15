"""Resize the client area without moving the cursor or activating the window."""
import ctypes
from ctypes import wintypes


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ('cbSize', wintypes.DWORD),
        ('rcMonitor', wintypes.RECT),
        ('rcWork', wintypes.RECT),
        ('dwFlags', wintypes.DWORD),
    ]


class WindowResizer:
    TARGET_SIZE = (1280, 720)
    # Keep position, stacking order and focus; queue work on the target thread.
    FLAGS = 0x0002 | 0x0004 | 0x0010 | 0x0200 | 0x4000
    # Keep size, stacking order and focus when moving an off-screen window.
    MOVE_FLAGS = 0x0001 | 0x0004 | 0x0010

    def __init__(self):
        self.api = ctypes.WinDLL('user32', use_last_error=True)
        for name in ('IsWindow', 'IsIconic', 'IsZoomed'):
            function = getattr(self.api, name)
            function.argtypes = [wintypes.HWND]
            function.restype = wintypes.BOOL
        for name in ('GetClientRect', 'GetWindowRect'):
            function = getattr(self.api, name)
            function.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
            function.restype = wintypes.BOOL
        self.api.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        self.api.ClientToScreen.restype = wintypes.BOOL
        self.api.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        self.api.MonitorFromWindow.restype = wintypes.HMONITOR
        self.api.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
        self.api.GetMonitorInfoW.restype = wintypes.BOOL
        self.api.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        self.api.ShowWindow.restype = wintypes.BOOL
        self.api.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        self.api.GetWindowLongW.restype = wintypes.LONG
        self.api.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND,
                                         ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                         ctypes.c_int, wintypes.UINT]
        self.api.SetWindowPos.restype = wintypes.BOOL

    def client_size(self, hwnd):
        if not self.api.IsWindow(hwnd):
            raise ValueError('게임 창이 닫혔습니다. 창을 다시 검색하세요.')
        rect = wintypes.RECT()
        if not self.api.GetClientRect(hwnd, ctypes.byref(rect)):
            raise ctypes.WinError(ctypes.get_last_error())
        return rect.right - rect.left, rect.bottom - rect.top

    def request(self, hwnd):
        width, height = self.client_size(hwnd)
        if self.api.IsIconic(hwnd) or self.api.IsZoomed(hwnd):
            raise ValueError('게임 창의 최소화·최대화를 해제한 뒤 사용하세요.')
        if self.api.GetWindowLongW(hwnd, -16) & 0x00C00000 != 0x00C00000:
            raise ValueError('게임을 일반 창 모드로 전환한 뒤 사용하세요.')
        if width <= 0 or height <= 0:
            raise ValueError('게임 화면 크기를 확인할 수 없습니다.')
        if (width, height) == self.TARGET_SIZE:
            return
        outer = wintypes.RECT()
        if not self.api.GetWindowRect(hwnd, ctypes.byref(outer)):
            raise ctypes.WinError(ctypes.get_last_error())
        # Measured physical-pixel frame margins account for the current DPI and
        # the game's own decorations without changing its window style.
        target_w = 1280 + (outer.right - outer.left - width)
        target_h = 720 + (outer.bottom - outer.top - height)
        if target_w < 1280 or target_h < 720:
            raise ValueError('게임 창 테두리 크기를 확인할 수 없습니다.')
        if not self.api.SetWindowPos(hwnd, None, 0, 0, target_w, target_h, self.FLAGS):
            raise ctypes.WinError(ctypes.get_last_error())

    def ensure_on_screen(self, hwnd, restore_minimized=True):
        """Restore a minimized window and move off-screen client areas into the monitor work area."""
        if not self.api.IsWindow(hwnd):
            raise ValueError('게임 창이 닫혔습니다. 창을 다시 검색하세요.')
        restored = False
        if self.api.IsIconic(hwnd):
            if not restore_minimized:
                return dict(minimized=True, restored=False, clipped=False, repositioned=False, still_clipped=False)
            self.api.ShowWindow(hwnd, 9)  # SW_RESTORE
            restored = True
            if self.api.IsIconic(hwnd):
                return dict(minimized=True, restored=False, clipped=False, repositioned=False, still_clipped=False)
        width, height = self.client_size(hwnd)
        if width <= 0 or height <= 0:
            return dict(minimized=False, restored=restored, clipped=False, repositioned=False, still_clipped=False)
        origin = wintypes.POINT(0, 0)
        if not self.api.ClientToScreen(hwnd, ctypes.byref(origin)):
            raise ctypes.WinError(ctypes.get_last_error())
        outer = wintypes.RECT()
        if not self.api.GetWindowRect(hwnd, ctypes.byref(outer)):
            raise ctypes.WinError(ctypes.get_last_error())
        monitor = self.api.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
        if not monitor:
            return dict(minimized=False, restored=restored, clipped=False, repositioned=False, still_clipped=False)
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        if not self.api.GetMonitorInfoW(monitor, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        mon = info.rcMonitor
        work = info.rcWork
        cx, cy = origin.x, origin.y
        clipped = (
            cx < mon.left
            or cy < mon.top
            or cx + width > mon.right
            or cy + height > mon.bottom
        )
        if not clipped:
            return dict(minimized=False, restored=restored, clipped=False, repositioned=False, still_clipped=False)
        max_cx = max(work.left, work.right - width)
        max_cy = max(work.top, work.bottom - height)
        target_cx = min(max(cx, work.left), max_cx)
        target_cy = min(max(cy, work.top), max_cy)
        new_x = outer.left + (target_cx - cx)
        new_y = outer.top + (target_cy - cy)
        moved = bool(self.api.SetWindowPos(hwnd, None, new_x, new_y, 0, 0, self.MOVE_FLAGS))
        still_clipped = (
            not moved
            or target_cx < mon.left
            or target_cy < mon.top
            or target_cx + width > mon.right
            or target_cy + height > mon.bottom
        )
        return dict(
            minimized=False,
            restored=restored,
            clipped=True,
            repositioned=moved,
            still_clipped=still_clipped,
        )
