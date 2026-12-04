"""Get told by Windows when an Excel window appears (no polling).

SetWinEventHook(EVENT_OBJECT_SHOW) out-of-context: the callback runs on the
installing thread while it pumps messages. It only filters by window class
and queues; all COM work happens later in the main loop.
"""

from __future__ import annotations

import ctypes
import logging
from ctypes import wintypes
from typing import Callable, Optional

log = logging.getLogger(__name__)

EVENT_OBJECT_SHOW = 0x8002
OBJID_WINDOW = 0
WINEVENT_OUTOFCONTEXT = 0x0000
WINEVENT_SKIPOWNPROCESS = 0x0002

_WINEVENTPROC = ctypes.WINFUNCTYPE(
    None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND,
    wintypes.LONG, wintypes.LONG, wintypes.DWORD, wintypes.DWORD)

WATCHED_CLASSES = ("XLMAIN", "EXCEL7", "#32770")   # #32770 = dialog boxes (VBA load error)


class ExcelWindowHook:
    def __init__(self, on_window: Callable[[int, str], None]):
        self._on_window = on_window
        self._proc = _WINEVENTPROC(self._callback)   # keep a reference: ctypes callback
        self._hook: Optional[int] = None
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._user32.SetWinEventHook.restype = wintypes.HANDLE
        self._user32.SetWinEventHook.argtypes = [
            wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE, _WINEVENTPROC,
            wintypes.DWORD, wintypes.DWORD, wintypes.DWORD]
        self._user32.UnhookWinEvent.argtypes = [wintypes.HANDLE]
        self._user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self._user32.GetAncestor.restype = wintypes.HWND
        self._user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]

    def start(self) -> bool:
        self._hook = self._user32.SetWinEventHook(
            EVENT_OBJECT_SHOW, EVENT_OBJECT_SHOW, None, self._proc, 0, 0,
            WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS)
        if not self._hook:
            log.error("SetWinEventHook failed: %s", ctypes.get_last_error())
            return False
        return True

    def stop(self) -> None:
        if self._hook:
            self._user32.UnhookWinEvent(self._hook)
            self._hook = None

    def _callback(self, _hook, _event, hwnd, id_object, id_child, _thread, _time):
        if id_object != OBJID_WINDOW or id_child != 0 or not hwnd:
            return
        buf = ctypes.create_unicode_buffer(32)
        if not self._user32.GetClassNameW(hwnd, buf, 32):
            return
        cls = buf.value
        if cls not in WATCHED_CLASSES:
            return
        top = hwnd if cls != "EXCEL7" else self._user32.GetAncestor(hwnd, 2)  # GA_ROOT
        try:
            self._on_window(int(top or hwnd), cls)
        except Exception:
            log.exception("window event handler failed")
