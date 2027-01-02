"""Reads the newest mails of many folders in the background, so a large PST never blocks the app."""

from __future__ import annotations

import threading
from typing import Any, Callable

from ..connectors.base import ALL_FOLDERS, SUBFOLDERS_SUFFIX, MailConnector, OperationPendingError
from .models import MailMessage

# One folder per Outlook call: anything else the user does waits for one folder at most
READ_FOLDERS_BATCH = 1
# Small sources are usually complete within this time and then need no progress display
FIRST_RESULT_WAIT_S = 1.0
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
        self, conn: MailConnector, store: str, path: str, limit: int, list_folders: Callable[[str], list[str]]
    ) -> None:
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

    def cancel(self) -> None:
        self._cancelled = True

    def mails(self) -> list[MailMessage]:
        with self._lock:
            return [m.model_copy(deep=True) for m in self._mails]

    def progress(self) -> dict[str, Any]:
        with self._lock:
            return {
                "done": self._done,
                "total": self._total,
                "finished": self.finished.is_set(),
                "error": self._error,
            }

    def _run(self) -> None:
        errors: list[str] = []
        try:
            todo = folders_to_read(self._path, self._list_folders(self._store))
            if not todo and self._path != ALL_FOLDERS:
                raise ValueError(f"Folder '{self._path.removesuffix(SUBFOLDERS_SUFFIX)}' not found.")
            with self._lock:
                self._total = len(todo)
            for start in range(0, len(todo), READ_FOLDERS_BATCH):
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
            self.finished.set()
