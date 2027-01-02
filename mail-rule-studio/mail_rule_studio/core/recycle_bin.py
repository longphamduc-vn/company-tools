"""Move one file to the Windows Recycle Bin, and refuse when Windows would delete it for good instead."""

from __future__ import annotations

import ctypes
import os
import sys

FO_DELETE = 3
# Silent, no confirmation, allow undo, no error window, and ask before a file is destroyed instead of recycled
RECYCLE_FLAGS = 0x0004 | 0x0010 | 0x0040 | 0x0400 | 0x4000
DRIVE_FIXED = 3
_BIT_BUCKET = r"Software\Microsoft\Windows\CurrentVersion\Explorer\BitBucket\Volume"


class RecycleError(OSError):
    """The file is still where it was."""


def _bin_problem(path: str) -> str:
    """Why this file would not fit in, or not go to, the Recycle Bin of its drive; "" when it would."""
    import winreg

    drive = os.path.splitdrive(path)[0] + "\\"
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    if path.startswith("\\\\") or kernel32.GetDriveTypeW(drive) != DRIVE_FIXED:
        return "Its drive has no Recycle Bin."
    volume = ctypes.create_unicode_buffer(60)
    if not kernel32.GetVolumeNameForVolumeMountPointW(drive, volume, 60):
        return "Its drive could not be checked."
    guid = volume.value[volume.value.find("{") : volume.value.find("}") + 1]
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, f"{_BIT_BUCKET}\\{guid}") as key:
            if winreg.QueryValueEx(key, "NukeOnDelete")[0]:
                return "The Recycle Bin is turned off for its drive."
            if os.path.getsize(path) > int(winreg.QueryValueEx(key, "MaxCapacity")[0]) * 1024**2:
                return "It is larger than the Recycle Bin of its drive."
    except FileNotFoundError:
        pass  # Windows has not stored settings for this drive yet: its defaults apply
    return ""


def recycle_file(path: str) -> None:
    if sys.platform != "win32":
        raise RecycleError("Files can only be recycled on Windows.")
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise RecycleError("The file was not found.")
    problem = _bin_problem(path)
    if problem:
        raise RecycleError(problem)

    from ctypes import wintypes

    class FileOperation(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", ctypes.c_void_p),
            ("pTo", ctypes.c_void_p),
            ("fFlags", ctypes.c_ushort),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    source = ctypes.create_unicode_buffer(path + "\0")  # the list of files ends with a second null
    operation = FileOperation(None, FO_DELETE, ctypes.addressof(source), None, RECYCLE_FLAGS, False, None, None)
    code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(operation))  # type: ignore[attr-defined]
    if os.path.exists(path):
        raise RecycleError(f"The file is still in use, or Windows refused (code {code}).")
