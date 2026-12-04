"""Orchestration logic, free of Win32 so it can be unit tested.

The tray app (``app.py``) feeds it events — an Excel instance appeared, a
workbook opened, a file landed in XLSTART — and gives it two callbacks:
``schedule(delay_s, fn)`` for bounded retries and ``notify(text, warn)``.
"""

from __future__ import annotations

import logging
import os
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

from . import live, xlstart

log = logging.getLogger(__name__)

RETRY_DELAYS = (0.5, 1.0, 2.0, 4.0, 8.0)   # Excel busy: retry a few times, then give up


class Engine:
    def __init__(self, schedule: Callable[[float, Callable[[], None]], None],
                 notify: Callable[[str, bool], None],
                 on_instance_gone: Callable[[object], None] = lambda key: None,
                 quarantine_dir: Optional[str] = None):
        self._schedule = schedule
        self._notify = notify
        self._on_gone = on_instance_gone
        self._quarantine_dir = quarantine_dir
        self._said: Set[Tuple[str, str]] = set()
        self.stats: Dict[str, int] = {"workbooks_scanned": 0, "workbooks_fixed": 0, "files_quarantined": 0}

    # ------------------------------------------------------------ helpers
    def _say(self, key: str, text: Optional[str], warn: bool = False) -> None:
        if not text or (key, text) in self._said:
            return
        self._said.add((key, text))
        log.info("notify: %s", text)
        self._notify(text, warn)

    def _retry(self, attempt: int, what: str, fn: Callable[[int], None]) -> None:
        if attempt < len(RETRY_DELAYS):
            log.info("Excel busy while %s; retry #%d", what, attempt + 1)
            self._schedule(RETRY_DELAYS[attempt], lambda: fn(attempt + 1))
        else:
            log.warning("Excel stayed busy, gave up %s", what)

    # ------------------------------------------------------------ workbooks
    def on_workbook(self, key: object, wb, attempt: int = 0) -> Optional[live.LiveResult]:
        """A workbook was opened (or found at a full scan) in Excel instance ``key``."""
        try:
            res = live.scan_and_fix(wb, on_dropper_closed=self._dropper_closed)
        except live.ExcelBusy:
            self._retry(attempt, "scanning a workbook", lambda a: self.on_workbook(key, wb, a))
            return None
        except live.ExcelGone:
            self._on_gone(key)
            return None
        except Exception:
            log.exception("unexpected error while scanning a workbook")
            return None
        self.stats["workbooks_scanned"] += 1
        if res.infected:
            log.info("%s: findings=%s removed=%s failed=%s save=%s vba_error=%s", res.full_name or res.workbook,
                     [f.kind.value for f in res.findings], res.removed, res.failed, res.save, res.vba_error)
            if res.handled:
                self.stats["workbooks_fixed"] += 1
            if res.removed:
                # something was really removed now: always tell the user, even if the same
                # file was cleaned earlier this session but closed without saving
                log.info("notify: %s", res.message())
                self._notify(res.message(), bool(res.failed))
            else:
                self._say(res.full_name or res.workbook, res.message(), warn=bool(res.failed))
        return res

    def scan_instance(self, key: object, app, attempt: int = 0) -> List[live.LiveResult]:
        """Full pass over one Excel instance: app hooks, then every workbook."""
        results = []
        try:
            hooks = live.fix_app_hooks(app)
            if hooks:
                self._say(f"hooks:{key}", "Đã vô hiệu hóa sự kiện mà virus KING cài vào Excel.")
            books = live.list_workbooks(app)
            for extra in (live._get(app, "StartupPath", ""), live._get(app, "AltStartupPath", "")):
                if extra:
                    self.sweep_xlstart([extra])
        except live.ExcelBusy:
            self._retry(attempt, "scanning an Excel instance", lambda a: self.scan_instance(key, app, a))
            return results
        except live.ExcelGone:
            self._on_gone(key)
            return results
        for wb in books:
            res = self.on_workbook(key, wb)
            if res is not None:
                results.append(res)
        return results

    # ------------------------------------------------------------ XLSTART
    def _dropper_closed(self, path: str) -> None:
        # Excel has released the dropper file: quarantine it now.
        self.on_xlstart_file(path)

    def sweep_xlstart(self, dirs: Iterable[str]) -> None:
        for out in xlstart.sweep(dirs, self._quarantine_dir):
            self._handle_outcome(out, 0)

    def on_xlstart_file(self, path: str, attempt: int = 0) -> None:
        if not os.path.exists(path):
            return
        self._handle_outcome(xlstart.check_file(path, self._quarantine_dir), attempt)

    def _handle_outcome(self, out: xlstart.XlstartOutcome, attempt: int) -> None:
        if out.moved_to:
            self.stats["files_quarantined"] += 1
        if out.locked or (out.error and not out.moved_to):
            # held by Excel (or just being written): try again shortly
            if attempt < len(RETRY_DELAYS):
                self._schedule(RETRY_DELAYS[attempt], lambda: self.on_xlstart_file(out.path, attempt + 1))
                return
        self._say(out.path, out.message(), warn=out.action.value != "quarantine")
