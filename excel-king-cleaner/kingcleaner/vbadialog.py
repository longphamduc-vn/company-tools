"""Auto-answer Excel's "An error occurred while loading 'KING'" VBA dialog.

Opening an infected workbook makes the VBA runtime ask whether to continue
loading the project. Answering "No" leaves the VBA project unloaded, so the
KING module can no longer be removed through COM. Excel KING Cleaner therefore presses
"Yes" — only on that exact dialog, owned by EXCEL.EXE — and then removes the
module as usual.
"""

from __future__ import annotations

import ctypes
import logging
import os
import re
from ctypes import wintypes
from typing import List, Optional

log = logging.getLogger(__name__)

DIALOG_CLASS = "#32770"
IDYES = 6
_WM_COMMAND = 0x0111
_BN_CLICKED = 0
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

# Title is the product name (not translated). The message names the broken
# module in quotes; localized Office builds use other quote characters.
_TITLE = re.compile(r"(?i)visual\s+basic")
_KING_QUOTED = re.compile(r"[‘'\"“«]KING[’'\"”»]")


def is_king_load_error(title: str, texts: List[str]) -> bool:
    return bool(_TITLE.search(title or "")) and any(_KING_QUOTED.search(t or "") for t in texts)


_user32 = ctypes.WinDLL("user32", use_last_error=True) if os.name == "nt" else None
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True) if os.name == "nt" else None
_ENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

if _user32 is not None:   # explicit prototypes: handles are 64-bit
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.EnumChildWindows.argtypes = [wintypes.HWND, _ENUMPROC, wintypes.LPARAM]
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetDlgItem.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetDlgItem.restype = wintypes.HWND
    _user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                     ctypes.POINTER(wintypes.DWORD)]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]


def _text(hwnd) -> str:
    n = _user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    _user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def _class(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(64)
    _user32.GetClassNameW(hwnd, buf, 64)
    return buf.value


def _children(hwnd) -> List[int]:
    out: List[int] = []
    cb = _ENUMPROC(lambda h, _: out.append(h) or True)
    _user32.EnumChildWindows(hwnd, cb, 0)
    return out


def _process_image(hwnd) -> str:
    pid = wintypes.DWORD()
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    h = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not h:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        _kernel32.CloseHandle(h)


def try_answer(hwnd: int, require_excel: bool = True) -> Optional[str]:
    """If ``hwnd`` is the KING load-error dialog, press Yes. Returns its text."""
    if _user32 is None or _class(hwnd) != DIALOG_CLASS:
        return None
    if require_excel and os.path.basename(_process_image(hwnd)).upper() != "EXCEL.EXE":
        return None
    title = _text(hwnd)
    kids = _children(hwnd)
    texts = [_text(k) for k in kids if _class(k).lower() == "static"]
    if not is_king_load_error(title, texts):
        return None
    yes = _user32.GetDlgItem(hwnd, IDYES)
    if not yes:
        return None
    _user32.PostMessageW(hwnd, _WM_COMMAND, (_BN_CLICKED << 16) | IDYES, yes)
    message = " ".join(t for t in texts if t)
    log.info("answered Yes to VBA dialog %r: %s", title, message)
    return message
