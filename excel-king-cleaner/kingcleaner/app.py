"""Excel KING Cleaner tray application: one STA thread, event driven, no polling.

Start-up: XLSTART sweep + one full scan of every running Excel instance.
Then it only reacts to:
  * Excel windows appearing        (SetWinEventHook)        -> attach + scan instance
  * Application.WorkbookOpen       (COM event per instance) -> scan that workbook
  * files appearing in XLSTART     (ReadDirectoryChangesW)  -> check / quarantine
The loop sleeps in MsgWaitForMultipleObjects; a timeout is only set when a
retry (Excel busy) is scheduled.
"""

from __future__ import annotations

import collections
import heapq
import itertools
import logging
import logging.handlers
import os
import sys
import threading
import time
from typing import Callable, Deque, List, Optional, Tuple

log = logging.getLogger("kingcleaner")

APP_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "KingCleaner")
LOG_DIR = os.path.join(APP_DIR, "logs")
_MUTEX_NAME = "Local\\KingCleaner.Tray"
_ERROR_ALREADY_EXISTS = 183
_INFINITE = 0xFFFFFFFF


def setup_logging() -> None:
    os.makedirs(LOG_DIR, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        os.path.join(LOG_DIR, "kingcleaner.log"), maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    if not getattr(sys, "frozen", False) and sys.stderr:
        root.addHandler(logging.StreamHandler())


def prepare_win32com() -> None:
    """In the frozen exe, let win32com generate its Excel wrappers in a writable folder."""
    if getattr(sys, "frozen", False):
        import win32com
        gen = os.path.join(APP_DIR, "gen_py")
        os.makedirs(gen, exist_ok=True)
        win32com.__gen_path__ = gen
        import win32com.client.gencache as gencache
        gencache.is_readonly = False


class KingCleanerApp:
    def __init__(self, smoke_seconds: Optional[float] = None):
        self._smoke = smoke_seconds
        self._queue: Deque[Tuple] = collections.deque()
        self._timers: List[Tuple[float, int, Callable[[], None]]] = []
        self._seq = itertools.count()
        self._notes: List[Tuple[str, bool]] = []
        self._quit = False
        self._wake = None

    # ------------------------------------------------------------ plumbing
    def _post(self, item: Tuple) -> None:
        """Thread-safe: queue work for the main loop and wake it."""
        import win32event
        self._queue.append(item)
        if self._wake is not None:
            win32event.SetEvent(self._wake)

    def schedule(self, delay: float, fn: Callable[[], None]) -> None:
        heapq.heappush(self._timers, (time.monotonic() + delay, next(self._seq), fn))

    def _timeout_ms(self) -> int:
        if not self._timers:
            return _INFINITE
        return max(0, int((self._timers[0][0] - time.monotonic()) * 1000))

    def _run_due(self) -> None:
        now = time.monotonic()
        while self._timers and self._timers[0][0] <= now:
            _, _, fn = heapq.heappop(self._timers)
            self._safe(fn)

    def _safe(self, fn: Callable[[], None]) -> None:
        try:
            fn()
        except Exception:
            log.exception("handler failed")

    def notify(self, text: str, warn: bool = False) -> None:
        self._notes.append((text, warn))

    def _flush_notes(self) -> None:
        if not self._notes:
            return
        notes, self._notes = self._notes, []
        warn = any(w for _, w in notes)
        if len(notes) == 1:
            text = notes[0][0]
        else:
            text = f"Đã xử lý {len(notes)} việc:\n" + "\n".join("• " + t for t, _ in notes)
        self._tray.notify(text[:255], warn)

    # ------------------------------------------------------------ handlers
    def _on_window(self, hwnd: int, cls: str) -> None:
        if cls == "#32770":
            # Answer the KING VBA dialogs right away (pure Win32, no COM): Excel is
            # blocked on them. "No" on the load error would leave KING unremovable;
            # "Debug" on the virus' run-time error would leave VBA in break mode.
            from . import excel_instances, vbadialog
            try:
                found = vbadialog.handle(hwnd)
                if found and found[0] == vbadialog.KING_COPY_ERROR:
                    # the virus macro was stopped: clean that Excel once it has settled
                    pid = excel_instances.window_pid(hwnd)
                    self.schedule(1.0, lambda: self._post(("rescan", pid)))
            except Exception:
                log.exception("could not inspect dialog %s", hwnd)
            return
        self._post(("window", hwnd, 0))

    def _on_workbook_open(self, pid: int, wb) -> None:
        self._post(("workbook", pid, wb))

    def _on_xlstart_file(self, path: str) -> None:
        # the dropper may still be being written: look at it a moment later
        self._post(("xlstart", path))

    def _handle_window(self, hwnd: int, attempt: int) -> None:
        from . import live
        self._registry.prune()
        try:
            if self._registry.known_pid(hwnd):
                return
            inst = self._registry.attach(hwnd)
        except Exception as exc:
            c = live.classify(exc)
            if getattr(exc, "winerror", None) == 1400 or (exc.args and exc.args[0] == 1400):
                log.debug("Excel window %s closed before attaching", hwnd)   # ERROR_INVALID_WINDOW_HANDLE
                return
            if isinstance(c, live.ExcelBusy) and attempt < 5:
                self.schedule(0.5 * (2 ** attempt), lambda: self._post(("window", hwnd, attempt + 1)))
            else:
                log.info("cannot attach to Excel window %s yet: %s", hwnd, exc)
            return
        if inst is None:
            log.info("Excel window %s has no workbook window yet; waiting for the next one", hwnd)
            return
        self._engine.scan_instance(inst.pid, inst.app)

    def _drain(self) -> None:
        while self._queue:
            item = self._queue.popleft()
            kind = item[0]
            if kind == "window":
                self._safe(lambda: self._handle_window(item[1], item[2]))
            elif kind == "workbook":
                self._safe(lambda: self._engine.on_workbook(item[1], item[2]))
            elif kind == "xlstart":
                self.schedule(1.0, lambda p=item[1]: self._engine.on_xlstart_file(p))
            elif kind == "rescan":
                inst = self._registry.instances.get(item[1])
                if inst is not None:
                    self._safe(lambda: self._engine.scan_instance(inst.pid, inst.app))
                else:   # not attached yet: quiet full pass (no "nothing found" toast)
                    self._safe(lambda: self._scan_all(startup=True))
            elif kind == "scan_all":
                self._safe(self._scan_all)
            elif kind == "quit":
                self._quit = True

    def _scan_all(self, startup: bool = False) -> None:
        from . import excel_instances, xlstart
        self._engine.sweep_xlstart(xlstart.candidate_dirs())
        for inst in list(self._registry.instances.values()):
            self._engine.scan_instance(inst.pid, inst.app)
        for hwnd in excel_instances.excel_main_windows():
            self._handle_window(hwnd, 0)
        if not startup:
            s = self._engine.stats
            if not self._notes:
                self.notify(f"Đã quét xong {len(self._registry.instances)} cửa sổ Excel — không thấy virus KING.")
            log.info("manual scan done: %s", s)

    # ------------------------------------------------------------ lifecycle
    def run(self) -> int:
        import pythoncom
        import win32api
        import win32event

        from . import excel_instances, vbom, xlstart
        from .engine import Engine
        from .tray import TrayIcon
        from .winevents import ExcelWindowHook

        mutex = win32event.CreateMutex(None, False, _MUTEX_NAME)
        if win32api.GetLastError() == _ERROR_ALREADY_EXISTS:
            win32api.MessageBox(0, "Excel KING Cleaner đang chạy ở khay hệ thống.", "Excel KING Cleaner", 0x40)
            return 0

        pythoncom.CoInitialize()
        self._wake = win32event.CreateEvent(None, False, False, None)
        self._tray = TrayIcon(on_scan=lambda: self._post(("scan_all",)),
                              on_open_logs=lambda: os.startfile(LOG_DIR),
                              on_quit=lambda: self._post(("quit",)))
        self._registry = excel_instances.InstanceRegistry(self._on_workbook_open)
        self._engine = Engine(schedule=self.schedule, notify=self.notify,
                              on_instance_gone=self._registry.drop)
        hook = ExcelWindowHook(self._on_window)
        try:
            blocked = [v for v in vbom.excel_versions() if vbom.policy_blocks(v)]
            vbom.enable()
            if blocked:
                self.notify("Chính sách công ty đang chặn quyền truy cập VBA: Excel KING Cleaner chỉ phát hiện "
                            "được module KING, không tự gỡ được.", True)
            if vbom.block_auto_macros():
                # virus code that has already run cannot be removed by VBA any more
                self.notify("Excel đang để “Enable all macros”: Excel KING Cleaner tạm chuyển sang “Disable with "
                            "notification” để virus KING không tự chạy khi mở file, và trả lại khi thoát. "
                            "Nếu Excel đang mở, hãy đóng hẳn rồi mở lại để áp dụng.")

            if not hook.start():
                self.notify("Không theo dõi được cửa sổ Excel mới — hãy dùng “Quét ngay”.", True)
            watcher = xlstart.FolderWatcher(self._on_xlstart_file)
            appdata_excel = os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Excel")
            try:
                os.makedirs(appdata_excel, exist_ok=True)   # Excel never run yet: watch it anyway
            except OSError:
                pass
            if not watcher.watch(appdata_excel, recursive=True):   # covers XLSTART being created
                log.info("not watching %s (missing)", appdata_excel)
            for d in xlstart.candidate_dirs():
                if not os.path.normcase(os.path.abspath(d)).startswith(os.path.normcase(appdata_excel)):
                    watcher.watch(d)

            self._scan_all(startup=True)
            n = len(self._registry.instances)
            if not self._notes:
                self.notify("Excel KING Cleaner đang bảo vệ Excel. "
                            + (f"Đã kiểm tra {n} Excel đang mở — không thấy virus KING." if n
                               else "Sẽ tự kiểm tra mỗi khi bạn mở file Excel."))
            if self._smoke:
                self.schedule(self._smoke, lambda: self._post(("quit",)))
            self._loop()
        finally:
            hook.stop()
            self._registry.close()
            self._tray.remove()
            vbom.restore()
            vbom.restore_macros()
            pythoncom.CoUninitialize()
            mutex.Close()
            log.info("Excel KING Cleaner stopped; stats=%s", self._engine.stats)
        return 0

    def _loop(self) -> None:
        import pythoncom
        import win32event

        self._flush_notes()
        while not self._quit:
            win32event.MsgWaitForMultipleObjects([self._wake], False, self._timeout_ms(),
                                                 win32event.QS_ALLINPUT)
            if pythoncom.PumpWaitingMessages():   # WM_QUIT
                break
            self._run_due()
            self._drain()
            self._flush_notes()
