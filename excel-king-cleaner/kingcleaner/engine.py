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

# Excel / VBA busy: retry with growing gaps for ~4 minutes, then give up. A VBA error
# box or break mode can last until the user reacts, so a few seconds is not enough.
RETRY_DELAYS = (0.5, 1.0, 2.0, 4.0, 8.0, 15.0, 30.0, 60.0, 60.0, 60.0)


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
        self._pending: Set[str] = set()   # workbooks with a retry already scheduled
        self.stats: Dict[str, int] = {"workbooks_scanned": 0, "workbooks_fixed": 0, "files_quarantined": 0}

    # ------------------------------------------------------------ helpers
    def _say(self, key: str, text: Optional[str], warn: bool = False) -> None:
        if not text or (key, text) in self._said:
            return
        self._said.add((key, text))
        log.info("notify: %s", text)
        self._notify(text, warn)

    def _retry(self, attempt: int, what: str, fn: Callable[[int], None]) -> bool:
        """Schedule another attempt; False when the retry budget is spent."""
        if attempt < len(RETRY_DELAYS):
            log.info("Excel busy while %s; retry #%d", what, attempt + 1)
            self._schedule(RETRY_DELAYS[attempt], lambda: fn(attempt + 1))
            return True
        log.warning("Excel stayed busy, gave up %s", what)
        return False

    @staticmethod
    def _fix_hooks(app) -> None:
        # Only a temporary block: the KING module re-arms the hooks whenever it runs
        # again, so this is logged (live.fix_app_hooks) but never announced as a fix.
        if app is not None:
            live.fix_app_hooks(app)

    @staticmethod
    def _book_id(wb) -> Optional[str]:
        try:
            return live._get(wb, "FullName", None) or None
        except Exception:
            return None

    # ------------------------------------------------------------ workbooks
    def on_workbook(self, key: object, wb, attempt: int = 0) -> Optional[live.LiveResult]:
        """A workbook was opened (or found at a full scan) in Excel instance ``key``."""
        book = self._book_id(wb)
        if book is not None:
            if attempt == 0 and book in self._pending:
                return None   # a retry for this workbook is already on its way
            self._pending.discard(book)

        def retry_later(what: str) -> bool:
            if not self._retry(attempt, what, lambda a: self.on_workbook(key, wb, a)):
                return False
            if book is not None:
                self._pending.add(book)
            return True

        try:
            # the virus re-arms Application.OnSheetActivate from inside the infected
            # workbook: disarm it before and after touching that workbook
            app = live._get(wb, "Application")
            self._fix_hooks(app)
            res = live.scan_and_fix(wb, on_dropper_closed=self._dropper_closed)
            self._fix_hooks(app)
        except live.VbaBusy as busy:
            log.info("%s: VBA not ready (%s)", busy.workbook, busy.detail)
            if not retry_later("waiting for VBA"):
                self._say(f"vba-busy:{busy.workbook}",
                          f"Phát hiện virus KING trong “{busy.workbook}” nhưng chưa gỡ được: "
                          + live.VBA_BUSY_MESSAGE, warn=True)
            return None
        except live.ExcelBusy:
            retry_later("scanning a workbook")
            return None
        except live.ExcelGone:
            self._on_gone(key)
            return None
        except Exception:
            log.exception("unexpected error while scanning a workbook")
            return None
        self.stats["workbooks_scanned"] += 1
        if res.infected:
            log.info("%s: findings=%s removed=%s failed=%s save=%s vba_error=%s",
                     res.full_name or res.workbook, [f.kind.value for f in res.findings], res.removed,
                     res.failed, res.save, res.vba_error)
            if res.retry and retry_later("removing the KING module"):
                return res   # VBA deferred the removal: report once the retries settle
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
            self._fix_hooks(app)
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
