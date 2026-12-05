"""Auto-answer the two VBA dialogs the KING virus causes in Excel.

* "An error occurred while loading 'KING'": answering "No" leaves the VBA
  project unloaded, so the KING module can no longer be removed through COM.
  Excel KING Cleaner presses "Yes" and then removes the module as usual.
* "Run-time error '1004': Copy method of Module class failed": the virus' own
  code failed while copying itself (``Modules("KING").Copy``). The box blocks
  Excel, and "Debug" leaves VBA in break mode where the module cannot be
  removed. Excel KING Cleaner presses "End" (stops the virus macro) and rescans.

Only these exact dialogs, owned by EXCEL.EXE, are ever answered.
"""

from __future__ import annotations

import ctypes
import logging
import os
import re
from ctypes import wintypes
from typing import List, Optional, Tuple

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
_COPY_MODULE_FAILED = re.compile(r"(?i)\bCopy\b.*\bModule\b")
_END_LABEL = re.compile(r"(?i)^\s*(end|kết thúc)\s*$")

KING_LOAD_ERROR = "king_load_error"
KING_COPY_ERROR = "king_copy_error"


def is_king_load_error(title: str, texts: List[str]) -> bool:
    return bool(_TITLE.search(title or "")) and any(_KING_QUOTED.search(t or "") for t in texts)


def is_king_copy_error(title: str, texts: List[str]) -> bool:
    """VBA run-time error 1004 raised by the virus' ``Modules("KING").Copy``."""
    joined = " ".join(t or "" for t in texts)
    return bool(_TITLE.search(title or "")) and "1004" in joined and bool(_COPY_MODULE_FAILED.search(joined))


def pick_end_button(buttons: List[Tuple[int, str]]) -> Optional[int]:
    """The "End" button among (hwnd, caption) of a run-time error box.

    The box always lays out Continue, End, Debug, Help: fall back to the
    second button when the caption is localized differently.
    """
    for hwnd, caption in buttons:
        if _END_LABEL.match((caption or "").replace("&", "")):
            return hwnd
    return buttons[1][0] if len(buttons) == 4 else None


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
    _user32.GetDlgCtrlID.argtypes = [wintypes.HWND]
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


def _press(dialog, button) -> None:
    ctrl_id = _user32.GetDlgCtrlID(button)
    _user32.PostMessageW(dialog, _WM_COMMAND, (_BN_CLICKED << 16) | (ctrl_id & 0xFFFF), button)


def _read_dialog(hwnd: int, require_excel: bool):
    """(title, static texts, buttons) of an Excel-owned dialog, else None."""
    if _user32 is None or _class(hwnd) != DIALOG_CLASS:
        return None
    if require_excel and os.path.basename(_process_image(hwnd)).upper() != "EXCEL.EXE":
        return None
    kids = _children(hwnd)
    texts = [_text(k) for k in kids if _class(k).lower() == "static"]
    buttons = [(k, _text(k)) for k in kids if _class(k).lower() == "button"]
    return _text(hwnd), texts, buttons


def try_answer(hwnd: int, require_excel: bool = True) -> Optional[str]:
    """If ``hwnd`` is the KING load-error dialog, press Yes. Returns its text."""
    found = handle(hwnd, require_excel)
    return found[1] if found and found[0] == KING_LOAD_ERROR else None


def handle(hwnd: int, require_excel: bool = True) -> Optional[Tuple[str, str]]:
    """Answer ``hwnd`` if it is one of the KING dialogs. Returns (kind, text)."""
    dialog = _read_dialog(hwnd, require_excel)
    if dialog is None:
        return None
    title, texts, buttons = dialog
    message = " ".join(t for t in texts if t)
    if is_king_load_error(title, texts):
        yes = _user32.GetDlgItem(hwnd, IDYES)
        if not yes:
            return None
        _press(hwnd, yes)
        log.info("answered Yes to VBA dialog %r: %s", title, message)
        return KING_LOAD_ERROR, message
    if is_king_copy_error(title, texts):
        end = pick_end_button(buttons)
        if not end:
            log.warning("KING run-time error box without an End button: %s", [c for _, c in buttons])
            return None
        _press(hwnd, end)
        log.info("pressed End on VBA dialog %r: %s", title, message)
        return KING_COPY_ERROR, message
    return None
