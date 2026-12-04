"""Find running Excel instances and subscribe to their WorkbookOpen event.

Each EXCEL.EXE process is one Application object. It is reached through a
workbook window (XLMAIN > XLDESK > EXCEL7) with WM_GETOBJECT/OBJID_NATIVEOM,
which — unlike the Running Object Table — works for every instance.
Instances are keyed by process id (Application.Hwnd changes in SDI Excel).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

log = logging.getLogger(__name__)

XLMAIN, XLDESK, EXCEL7 = "XLMAIN", "XLDESK", "EXCEL7"
_WM_GETOBJECT = 0x003D
_OBJID_NATIVEOM = -16
_SMTO_ABORTIFHUNG = 0x0002
_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def window_pid(hwnd: int) -> int:
    import win32process
    return win32process.GetWindowThreadProcessId(hwnd)[1]


def process_alive(pid: int) -> bool:
    import win32api
    import win32process
    try:
        h = win32api.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    except Exception:
        return False
    try:
        return win32process.GetExitCodeProcess(h) == _STILL_ACTIVE
    finally:
        h.Close()


def excel_main_windows() -> List[int]:
    import win32gui
    found: List[int] = []

    def cb(hwnd, _):
        try:
            if win32gui.GetClassName(hwnd) == XLMAIN:
                found.append(hwnd)
        except Exception:
            pass
        return True

    win32gui.EnumWindows(cb, None)
    return found


def application_from_window(xlmain_hwnd: int):
    """Application object behind an XLMAIN window, or None (no workbook window yet)."""
    import pythoncom
    import win32com.client
    import win32gui

    desk = win32gui.FindWindowEx(xlmain_hwnd, 0, XLDESK, None)
    child = win32gui.FindWindowEx(desk, 0, EXCEL7, None) if desk else 0
    if not child:
        return None
    _, lres = win32gui.SendMessageTimeout(child, _WM_GETOBJECT, 0, _OBJID_NATIVEOM,
                                          _SMTO_ABORTIFHUNG, 2000)
    if not lres:
        return None
    window = win32com.client.Dispatch(pythoncom.ObjectFromLresult(lres, pythoncom.IID_IDispatch, 0))
    return window.Application


class _AppEvents:
    """Sink for Excel.Application events. Must stay tiny: Excel waits for it."""

    _reking_post: Callable[[int, object], None]
    _reking_pid: int

    def OnWorkbookOpen(self, wb):  # noqa: N802 (COM event name)
        self._reking_post(self._reking_pid, wb)


@dataclass
class Instance:
    pid: int
    app: object
    sink: Optional[object]


class InstanceRegistry:
    def __init__(self, on_workbook_open: Callable[[int, object], None]):
        self._post = on_workbook_open
        self.instances: Dict[int, Instance] = {}

    def attach(self, xlmain_hwnd: int) -> Optional[Instance]:
        """Attach to the instance owning ``xlmain_hwnd``; None if not possible yet."""
        import win32com.client

        pid = window_pid(xlmain_hwnd)
        if pid in self.instances:
            return None
        app = application_from_window(xlmain_hwnd)
        if app is None:
            return None
        sink = None
        try:
            sink = win32com.client.WithEvents(app, _AppEvents)
            sink._reking_post = self._wrap
            sink._reking_pid = pid
        except Exception:
            log.exception("could not subscribe to Excel events (pid %s); scans still run", pid)
        inst = Instance(pid, app, sink)
        self.instances[pid] = inst
        log.info("attached to Excel pid %s", pid)
        return inst

    def _wrap(self, pid: int, wb) -> None:
        import win32com.client
        try:
            wb = win32com.client.Dispatch(wb)
        except Exception:
            pass
        self._post(pid, wb)

    def known_pid(self, hwnd: int) -> bool:
        return window_pid(hwnd) in self.instances

    def drop(self, pid: int) -> None:
        inst = self.instances.pop(pid, None)
        if inst is not None:
            try:
                if inst.sink is not None:
                    inst.sink.close()
            except Exception:
                pass
            log.info("detached from Excel pid %s", pid)

    def prune(self) -> None:
        for pid in [p for p in self.instances if not process_alive(p)]:
            self.drop(pid)

    def close(self) -> None:
        for pid in list(self.instances):
            self.drop(pid)
