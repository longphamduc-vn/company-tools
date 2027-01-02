"""Reads mail in the background, so a large folder or PST never blocks the app."""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Optional

from ..connectors.base import ALL_FOLDERS, SUBFOLDERS_SUFFIX, MailConnector, OperationPendingError
from .models import MailMessage

# One folder per Outlook call: anything else the user does waits for one folder at most
READ_FOLDERS_BATCH = 1
# Small sources are usually complete within this time and then need no progress display
FIRST_RESULT_WAIT_S = 1.0
DETAILS_BATCH = 5
SENT_FOLDER_NAMES = ("sent items", "sent", "sent mail", "thư đã gửi", "mục đã gửi")


def is_multi_folder(path: str) -> bool:
    return path == ALL_FOLDERS or path.endswith(SUBFOLDERS_SUFFIX)


def folders_to_read(path: str, folders: list[str]) -> list[str]:
    if path == ALL_FOLDERS:
        # The sender of sent mail is always the user, which is useless for rules
        return [f for f in folders if f.rsplit("/", 1)[-1].casefold() not in SENT_FOLDER_NAMES]
    top = path.removesuffix(SUBFOLDERS_SUFFIX).casefold()
    return [f for f in folders if f.casefold() == top or f.casefold().startswith(top + "/")]


class FolderReader:
    def __init__(
        self, conn: MailConnector, store: str, path: str, limit: int, list_folders: Callable[[str], list[str]],
        may_read: Optional[threading.Event] = None, shown: Optional[list[MailMessage]] = None,
    ) -> None:
        self._may_read = may_read
        self._shown = shown or []  # what was read last time, listed until this reading is complete
        self.key = (store.casefold(), path.casefold(), limit)
        self._conn, self._store, self._path, self._limit, self._list_folders = conn, store, path, limit, list_folders
        self._lock = threading.Lock()
        self._mails: list[MailMessage] = []
        self._cancelled = False
        self._done = self._total = 0
        self._error = ""
        self.finished = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, name="mrs-source-reader", daemon=True).start()
        self.finished.wait(FIRST_RESULT_WAIT_S)

    finished_at = 0.0
    failure: Optional[Exception] = None
    _shown: list[MailMessage] = []

    def cancel(self) -> None:
        self._cancelled = True

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def mails(self) -> list[MailMessage]:
        with self._lock:
            mails = self._mails
            if self._shown and (not self.finished.is_set() or (self._error and not mails)):
                found = {m.entry_id for m in mails}
                mails = [*mails, *(m for m in self._shown if m.entry_id not in found)]
                mails = sorted(mails, key=lambda m: m.received_at, reverse=True)[: self._limit]
            return [m.model_copy(deep=True) for m in mails]

    def progress(self) -> dict[str, Any]:
        with self._lock:
            return {
                "done": self._done,
                "total": self._total,
                "finished": self.finished.is_set(),
                "error": self._error,
            }

    def _run(self) -> None:
        try:
            self._read()
        finally:
            self.finished_at = time.monotonic()
            self.finished.set()

    def _read(self) -> None:
        errors: list[str] = []
        try:
            todo = folders_to_read(self._path, self._list_folders(self._store))
            if not todo and self._path != ALL_FOLDERS:
                raise ValueError(f"Folder '{self._path.removesuffix(SUBFOLDERS_SUFFIX)}' not found.")
            with self._lock:
                self._total = len(todo)
            for start in range(0, len(todo), READ_FOLDERS_BATCH):
                while self._may_read is not None and not self._may_read.wait(0.5) and not self._cancelled:
                    pass  # the user's own work in Outlook goes first
                if self._cancelled:
                    return
                batch = todo[start : start + READ_FOLDERS_BATCH]
                try:
                    mails, failed = self._conn.read_mail_folders(self._store, batch, self._limit)
                except OperationPendingError:
                    raise
                except Exception as exc:
                    mails, failed = [], [f"{batch[0]}: {exc}"] * len(batch)
                errors.extend(failed)
                with self._lock:
                    merged = sorted([*self._mails, *mails], key=lambda m: m.received_at, reverse=True)
                    self._mails = merged[: self._limit]
                    self._done += len(batch)
        except Exception as exc:
            errors.append(str(exc))
        finally:
            with self._lock:
                if errors:
                    self._error = f"{len(errors)} folder(s) of '{self._store}' could not be read. {errors[0]}"


class SingleFolderReader(FolderReader):
    """One folder is one Outlook call: it cannot be split, so the app shows `shown` until the answer comes."""

    # Outlook answers one call at a time; a folder the user has already left is skipped instead of queued
    _turn = threading.Lock()

    def __init__(
        self, store: str, path: str, limit: int, read: Callable[[], list[MailMessage]], shown: list[MailMessage]
    ) -> None:
        self.key = (store.casefold(), path.casefold(), limit)
        self._read_folder = read
        self._lock = threading.Lock()
        self._mails = shown
        self._cancelled = False
        self._done, self._total = 0, 1
        self._error = ""
        self.finished = threading.Event()

    def _read(self) -> None:
        with self._turn:
            if self._cancelled:
                return
            try:
                mails = self._read_folder()
            except Exception as exc:
                self.failure = exc  # the mails read before stay listed
                return
        with self._lock:
            self._mails = mails
            self._done = 1


class DetailsLoader:
    """Opens mails in Outlook for rules on body, headers or attachments, a few at a time."""

    def __init__(
        self, load: Callable[[list[MailMessage]], None], may_read: Optional[threading.Event] = None
    ) -> None:
        self._may_read = may_read
        self._load = load
        self._lock = threading.Lock()
        self._wanted: list[MailMessage] = []
        self._tried: set[str] = set()
        self._idle = threading.Event()
        self._idle.set()

    @property
    def busy(self) -> bool:
        return not self._idle.is_set()

    def retry_failed(self) -> None:
        with self._lock:
            self._tried.clear()

    def want(self, mails: list[MailMessage]) -> None:
        """Replaces what is still waiting, so mails of a source the user left are not opened."""
        with self._lock:
            self._wanted = [m for m in mails if m.entry_id not in self._tried]
            start = bool(self._wanted) and self._idle.is_set()
            if start:
                self._idle.clear()
        if start:
            threading.Thread(target=self._run, name="mrs-details", daemon=True).start()
            self._idle.wait(FIRST_RESULT_WAIT_S)

    def _run(self) -> None:
        while True:
            if self._may_read is not None:
                self._may_read.wait()
            with self._lock:
                batch, self._wanted = self._wanted[:DETAILS_BATCH], self._wanted[DETAILS_BATCH:]
                if not batch:
                    self._idle.set()
                    return
                self._tried.update(m.entry_id for m in batch)
            try:
                self._load(batch)
            except Exception:
                pass  # these mails stay undecided; ↻ tries again
