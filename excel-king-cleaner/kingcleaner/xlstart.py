"""Excel startup folders: find, quarantine and watch for the KING dropper."""

from __future__ import annotations

import logging
import os
import shutil
import stat
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Iterable, List, Optional

from . import signatures as sig
from .filescan import scan_file

log = logging.getLogger(__name__)


def candidate_dirs(extra: Iterable[str] = ()) -> List[str]:
    """XLSTART folders of the current user and of the Office installs, plus extras
    (Application.StartupPath / AltStartupPath reported by a running Excel)."""
    dirs = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        dirs.append(os.path.join(appdata, "Microsoft", "Excel", "XLSTART"))
    for env in ("ProgramFiles", "ProgramFiles(x86)"):
        pf = os.environ.get(env)
        if not pf:
            continue
        for sub in (r"Microsoft Office\root\Office16", r"Microsoft Office\Office16",
                    r"Microsoft Office\Office15", r"Microsoft Office\Office14"):
            dirs.append(os.path.join(pf, sub, "XLSTART"))
    dirs.extend(p for p in extra if p)
    seen, out = set(), []
    for d in dirs:
        key = os.path.normcase(os.path.abspath(d))
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


@dataclass
class XlstartOutcome:
    path: str
    action: sig.XlstartAction
    moved_to: Optional[str] = None
    error: Optional[str] = None
    locked: bool = False          # could not even read it (Excel holds it): retry later

    def message(self) -> Optional[str]:
        name = os.path.basename(self.path)
        if self.locked:
            return None
        if self.action is sig.XlstartAction.QUARANTINE:
            if self.moved_to:
                return f"Đã cách ly file phát tán virus “{name}” khỏi thư mục khởi động Excel."
            return (f"Phát hiện file phát tán “{name}” trong thư mục khởi động Excel nhưng chưa "
                    f"cách ly được ({self.error}). Excel KING Cleaner sẽ thử lại khi Excel nhả file.")
        if self.action is sig.XlstartAction.REPORT:
            return (f"Có file tên “{name}” trong thư mục khởi động Excel nhưng không thấy mã virus — "
                    "Excel KING Cleaner giữ nguyên file này.")
        return None


def quarantine_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "KingCleaner", "quarantine")


def quarantine(path: str, dest_dir: Optional[str] = None) -> str:
    """Move a file into quarantine with a non-Excel extension. Returns new path."""
    dest_dir = dest_dir or quarantine_dir()
    os.makedirs(dest_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = os.path.join(dest_dir, f"{stamp}_{os.path.basename(path)}.quarantined")
    try:
        os.chmod(path, stat.S_IWRITE)
    except OSError:
        pass
    shutil.move(path, dest)
    return dest


def check_file(path: str, dest_dir: Optional[str] = None) -> XlstartOutcome:
    name = os.path.basename(path)
    if not sig.is_dropper_filename(name):
        return XlstartOutcome(path, sig.XlstartAction.IGNORE)
    try:
        virus = scan_file(path).content_is_virus
    except OSError as exc:
        # held open by Excel: the name alone is not enough to act; retry once it is released
        return XlstartOutcome(path, sig.XlstartAction.REPORT, error=str(exc), locked=True)
    except ValueError:
        virus = False
    action = sig.xlstart_decision(name, virus)
    out = XlstartOutcome(path, action)
    if action is sig.XlstartAction.QUARANTINE:
        try:
            out.moved_to = quarantine(path, dest_dir)
            log.info("quarantined %s -> %s", path, out.moved_to)
        except OSError as exc:
            out.error = str(exc)
    return out


def sweep(dirs: Iterable[str], dest_dir: Optional[str] = None) -> List[XlstartOutcome]:
    outcomes = []
    for d in dirs:
        try:
            entries = os.listdir(d)
        except OSError:
            continue
        for fn in entries:
            if sig.is_dropper_filename(fn):
                outcomes.append(check_file(os.path.join(d, fn), dest_dir))
    return outcomes


class FolderWatcher:
    """Blocking ReadDirectoryChangesW per folder on daemon threads.

    ``on_file(path)`` is called (from a worker thread) for every created or
    renamed-to file whose name is a dropper name; the callback must be
    thread-safe (the app just queues it).
    """

    def __init__(self, on_file: Callable[[str], None]):
        self._on_file = on_file
        self._threads: List[threading.Thread] = []

    def watch(self, folder: str, recursive: bool = False) -> bool:
        if not os.path.isdir(folder):
            return False
        t = threading.Thread(target=self._run, args=(folder, recursive), daemon=True,
                             name=f"watch:{folder}")
        t.start()
        self._threads.append(t)
        return True

    def _run(self, folder: str, recursive: bool) -> None:
        import win32con
        import win32file

        handle = win32file.CreateFile(
            folder, 0x0001,  # FILE_LIST_DIRECTORY
            win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE,
            None, win32con.OPEN_EXISTING, win32con.FILE_FLAG_BACKUP_SEMANTICS, None)
        flags = win32con.FILE_NOTIFY_CHANGE_FILE_NAME | win32con.FILE_NOTIFY_CHANGE_LAST_WRITE
        try:
            while True:
                for action, rel in win32file.ReadDirectoryChangesW(handle, 8192, recursive, flags):
                    if action in (1, 3, 5) and sig.is_dropper_filename(rel):  # added/modified/renamed-new
                        self._on_file(os.path.join(folder, rel))
        except Exception as exc:  # folder deleted, handle closed at exit, ...
            log.info("stopped watching %s: %s", folder, exc)
        finally:
            try:
                handle.Close()
            except Exception:
                pass
