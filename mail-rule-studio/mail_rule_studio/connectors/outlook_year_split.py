"""Outlook COM part of "split mail by sent year": folder listing, full header scan, exact restore, plain attach."""

from __future__ import annotations

import os
import time
from typing import Any, Callable, Optional

from ..core.models import FolderStat, MailHeader, StoreHealthInfo
from ..core.recycle_bin import recycle_file
from ..core.yaml_store import normalize_folder_path

OL_FOLDER_INBOX = 6
OL_MAIL_ITEM = 0
# Deleted Items, Outbox, Drafts, Conflicts, Sync Issues, Local Failures, Server Failures, Junk
EXCLUDED_DEFAULT_FOLDERS = (3, 4, 16, 19, 20, 21, 22, 23)
# Fallback for stores (mostly PST and IMAP) that do not report their default folders
EXCLUDED_FOLDER_NAMES = {
    "deleted items",
    "trash",
    "outbox",
    "drafts",
    "junk email",
    "junk e-mail",
    "junk",
    "spam",
    "sync issues",
    "search folders",
    "thư đã xóa",
    "hộp thư đi",
    "thư nháp",
    "bản nháp",
    "email rác",
    "thư rác",
}
# Sent Items, Inbox, RSS Feeds: shown with their mail, never removed
KEPT_DEFAULT_FOLDERS = (5, 6, 25)
KEPT_FOLDER_NAMES = {
    "inbox",
    "hộp thư đến",
    "sent items",
    "sent",
    "sent mail",
    "thư đã gửi",
    "mục đã gửi",
    "rss feeds",
    "archive",
    "[gmail]",
    "[google mail]",
}
DELETED_FOLDER_NAMES = {"deleted items", "trash", "thư đã xóa", "thùng rác"}
MEASURE_BATCH_SIZE = 500
INBOX_NAMES = ("inbox", "hộp thư đến")
IMAP_CONTAINERS = {"[gmail]", "[google mail]"}

PR_SENDER_SMTP_ADDRESS = "http://schemas.microsoft.com/mapi/proptag/0x5D01001F"
PR_SENDER_EMAIL_ADDRESS = "http://schemas.microsoft.com/mapi/proptag/0x0C1F001F"
PR_MESSAGE_SIZE = "http://schemas.microsoft.com/mapi/proptag/0x0E080003"
PR_HASATTACH = "http://schemas.microsoft.com/mapi/proptag/0x0E1B000B"
PR_INTERNET_MESSAGE_ID = "http://schemas.microsoft.com/mapi/proptag/0x1035001F"
# Outlook tables cut text off at this length, so a longer ID may only look the same
TABLE_TEXT_LIMIT = 255
PR_MESSAGE_FLAGS = "http://schemas.microsoft.com/mapi/proptag/0x0E070003"
MSGFLAG_UNSENT = 0x00000008

WALK_BATCH_SIZE = 40
WALK_STEP_S = 0.25
SKIP_BATCH_SIZE = 1000


def escape_folder_name(name: str) -> str:
    """Outlook allows slashes inside a folder name; escape them like Outlook's own FolderPath does."""
    return name.strip().replace("/", "%2F").replace("\\", "%5C")


def _unescape_folder_name(part: str) -> str:
    return part.replace("%2F", "/").replace("%5C", "\\")


def _local_iso(value: Any) -> str:
    """ISO text of a local Outlook date, or "" when it is missing (Outlook uses 1 Jan 4501 for "no date")."""
    year = getattr(value, "year", 0)
    if not 1980 <= year < 4500:
        return ""
    # pywin32 labels these local times as UTC, so the offset must be dropped and never converted
    return value.strftime("%Y-%m-%dT%H:%M:%S")


def _default_folder_id(store: Any, kind: int) -> str:
    try:
        return str(store.GetDefaultFolder(kind).EntryID)
    except Exception:
        return ""


def _child_by_name(folder: Any, part: str) -> Any:
    wanted = escape_folder_name(part).casefold()
    for sub in folder.Folders:
        if escape_folder_name(str(sub.Name)).casefold() == wanted:
            return sub
    return None


class FolderFinder:
    """Finds or creates many folders of one store, reading the subfolders of each folder only once."""

    def __init__(self, root: Any) -> None:
        self._found: dict[str, Any] = {"": root}
        self._children: dict[str, dict[str, Any]] = {}

    def find_or_create(self, folder_path: str) -> Any:
        key = ""
        for part in (p for p in normalize_folder_path(folder_path).split("/") if p):
            parent = self._found[key]
            if key not in self._children:
                by_name: dict[str, Any] = {}
                for sub in parent.Folders:
                    by_name.setdefault(escape_folder_name(str(sub.Name)).casefold(), sub)
                self._children[key] = by_name
            name = escape_folder_name(part).casefold()
            folder = self._children[key].get(name)
            if folder is None:
                folder = self._children[key][name] = parent.Folders.Add(_unescape_folder_name(part))
            key = f"{key}/{name}"
            self._found[key] = folder
        return self._found[key]


def _resolve_folder(store: Any, folder_path: str, create_missing: bool = False) -> tuple[Any, str]:
    """Return the folder and its real path. "Inbox" also finds an inbox with a localised name."""
    current = store.GetRootFolder()
    real_path: list[str] = []
    for depth, part in enumerate(p for p in normalize_folder_path(folder_path).split("/") if p):
        found = _child_by_name(current, part)
        if found is None and depth == 0 and part.casefold() in INBOX_NAMES:
            try:
                found = store.GetDefaultFolder(OL_FOLDER_INBOX)
            except Exception:
                found = None
        if found is None:
            if not create_missing:
                raise ValueError(f"Folder '{part}' not found in path '{folder_path}'.")
            found = current.Folders.Add(_unescape_folder_name(part))
        current = found
        real_path.append(escape_folder_name(str(found.Name)))
    return current, "/".join(real_path)


def _archive_path(store: Any, real_path: str) -> str:
    """Path to use in another store: the real inbox is always called "Inbox" there."""
    first, _, rest = real_path.partition("/")
    if not first:
        return ""
    inbox_id = _default_folder_id(store, OL_FOLDER_INBOX)
    if inbox_id:
        top = _child_by_name(store.GetRootFolder(), first)
        is_inbox = top is not None and str(getattr(top, "EntryID", "")) == inbox_id
    else:
        is_inbox = first.casefold() in INBOX_NAMES
    if not is_inbox:
        return real_path
    return f"Inbox/{rest}" if rest else "Inbox"


def _delivery_use(ns: Any, store: Any) -> str:
    store_id = str(store.StoreID)
    if str(ns.DefaultStore.StoreID) == store_id:
        return "It is the default data file of Outlook."
    for account in ns.Accounts:
        try:
            delivers_here = str(account.DeliveryStore.StoreID) == store_id
        except Exception:
            continue  # accounts without a data file of their own
        if delivers_here:
            return "An email account delivers its mail to this file."
    return ""


def _next_used_folder(stack: list[tuple[Any, str]], until: Optional[float]) -> Optional[str]:
    """Look for items of any type in every folder. "" when there are none, None when time ran out first."""
    while stack:
        if until is not None and time.monotonic() > until:
            return None
        folder, path = stack.pop()
        count = int(folder.Items.Count)
        if count:
            return f"It holds {count:,} item(s) in '{path or 'the top level'}'."
        stack.extend((sub, f"{path}/{sub.Name}" if path else str(sub.Name)) for sub in folder.Folders)
    return ""


class _HeaderCursor:
    """An open MAPI table plus its position, so each batch continues instead of re-reading the folder."""

    def __init__(self, store: Any, folder_path: str) -> None:
        folder, self.real_path = _resolve_folder(store, folder_path)
        self.archive_path = _archive_path(store, self.real_path)
        self.position = 0
        self.table = folder.GetTable()
        columns = self.table.Columns
        self.index = {str(columns.Item(i).Name): i - 1 for i in range(1, int(columns.Count) + 1)}
        # Built-in names give local time. The same dates added by namespace would be UTC.
        for name in ("EntryID", "Subject", "MessageClass", "SentOn", "ReceivedTime"):
            self._add(name)
        for name in (
            PR_SENDER_SMTP_ADDRESS,
            PR_SENDER_EMAIL_ADDRESS,
            PR_MESSAGE_SIZE,
            PR_MESSAGE_FLAGS,
            PR_INTERNET_MESSAGE_ID,
            PR_HASATTACH,
            "SenderName",
        ):
            try:
                self._add(name)
            except Exception:
                pass
        try:
            # Oldest first: mail arriving during the scan lands at the end and shifts nothing
            self.table.Sort("[ReceivedTime]", False)
        except Exception:
            pass

    def _add(self, name: str) -> None:
        if name not in self.index:
            self.table.Columns.Add(name)
            self.index[name] = int(self.table.Columns.Count) - 1

    def read(self, start: int, count: int) -> tuple[list[Any], bool]:
        while self.position < start and not self.table.EndOfTable:
            skipped = self.table.GetArray(min(SKIP_BATCH_SIZE, start - self.position))
            if not skipped:
                break
            self.position += len(skipped)
        if self.position < start or self.table.EndOfTable:
            return [], False
        rows = list(self.table.GetArray(count) or [])
        self.position += len(rows)
        return rows, bool(rows) and not self.table.EndOfTable

    def value(self, row: Any, name: str) -> Any:
        idx = self.index.get(name)
        return row[idx] if idx is not None and idx < len(row) else None


class OutlookYearSplitMixin:
    """Mixed into OutlookCOMConnector, which provides `_worker` and `_find_store`."""

    _worker: Any
    _find_store: Any
    _move_targets: dict[Any, Any]
    # Only touched on the COM thread
    _mail_folder_ids: dict[tuple[str, str], str]
    _header_cursor: Optional[tuple[tuple[str, str], _HeaderCursor]] = None

    def list_mail_folders(self, store_name: str) -> list[str]:
        found: list[str] = []
        stack: list[tuple[Any, str, int]] = []
        excluded_ids: set[str] = set()
        started = False

        def _push_children(folder: Any, path: str, depth: int) -> None:
            children = [(sub, path, depth) for sub in folder.Folders]
            stack.extend(reversed(children))

        def _run(app: Any, ns: Any) -> bool:
            nonlocal started
            if not started:
                started = True
                store = self._find_store(ns, store_name)
                excluded_ids.update(_default_folder_id(store, kind) for kind in EXCLUDED_DEFAULT_FOLDERS)
                try:
                    excluded_ids.update(str(f.EntryID) for f in store.GetSearchFolders())
                except Exception:
                    pass
                excluded_ids.discard("")
                _push_children(store.GetRootFolder(), "", 0)
            # Slow files get small steps: whatever else the user does waits for one step at most
            until = time.monotonic() + WALK_STEP_S
            for _ in range(WALK_BATCH_SIZE):
                if not stack or time.monotonic() > until:
                    break
                folder, parent, depth = stack.pop()
                name = str(folder.Name).strip()
                by_name = depth == 0 or parent.casefold() in IMAP_CONTAINERS
                if (by_name and name.casefold() in EXCLUDED_FOLDER_NAMES) or str(
                    getattr(folder, "EntryID", "")
                ) in excluded_ids:
                    continue
                escaped = escape_folder_name(name)
                path = f"{parent}/{escaped}" if parent else escaped
                if int(getattr(folder, "DefaultItemType", OL_MAIL_ITEM)) == OL_MAIL_ITEM:
                    found.append(path)
                    self._mail_folder_ids[(store_name.casefold(), path)] = str(getattr(folder, "EntryID", ""))
                _push_children(folder, path, depth + 1)
            return bool(stack)

        while self._worker.submit(_run, timeout=60.0):
            pass
        return found

    def list_all_folders(self, store_name: str) -> list[FolderStat]:
        found: list[FolderStat] = []
        # Folder, path of its parent, and the reason that protects everything in the branch
        stack: list[tuple[Any, str, str]] = []
        skipped_ids: set[str] = set()
        needed_ids: set[str] = set()
        deleted_id = ""
        started = False

        def _run(app: Any, ns: Any) -> bool:
            nonlocal started, deleted_id
            if not started:
                started = True
                store = self._find_store(ns, store_name)
                deleted_id = _default_folder_id(store, 3)
                needed_ids.update(_default_folder_id(store, kind) for kind in (*EXCLUDED_DEFAULT_FOLDERS, *KEPT_DEFAULT_FOLDERS))
                try:
                    skipped_ids.update(str(f.EntryID) for f in store.GetSearchFolders())
                except Exception:
                    pass
                needed_ids.discard("")
                stack.extend(reversed([(sub, "", "") for sub in store.GetRootFolder().Folders]))
            until = time.monotonic() + WALK_STEP_S
            while stack and time.monotonic() < until:
                folder, parent, branch_reason = stack.pop()
                entry_id = str(getattr(folder, "EntryID", "") or "")
                if entry_id and entry_id in skipped_ids:
                    continue
                name = str(folder.Name)
                known_name = name.strip().casefold() if not parent or parent.casefold() in IMAP_CONTAINERS else ""
                reason = branch_reason
                if (deleted_id and entry_id == deleted_id) or known_name in DELETED_FOLDER_NAMES:
                    reason = branch_reason = "In Deleted Items. Empty that folder in Outlook."
                elif entry_id in needed_ids or known_name in EXCLUDED_FOLDER_NAMES or known_name in KEPT_FOLDER_NAMES:
                    reason = reason or "Outlook needs this folder."
                elif int(getattr(folder, "DefaultItemType", OL_MAIL_ITEM)) != OL_MAIL_ITEM:
                    reason = reason or "Not a mail folder."
                elif not entry_id:
                    reason = reason or "Outlook does not identify this folder."
                path = f"{parent}/{escape_folder_name(name)}" if parent else escape_folder_name(name)
                found.append(FolderStat(path=path, entry_id=entry_id, protected=reason))
                stack.extend(reversed([(sub, path, branch_reason) for sub in folder.Folders]))
            return bool(stack)

        while self._worker.submit(_run, timeout=60.0):
            pass
        return found

    def measure_folder(self, store_name: str, folder: FolderStat, should_stop: Callable[[], bool]) -> None:
        table: Any = None
        columns: dict[str, int] = {}
        rows_read = count = size = 0
        oldest = newest = ""

        def _run(app: Any, ns: Any) -> bool:
            nonlocal table, rows_read, count, size, oldest, newest
            if table is None:
                store = self._find_store(ns, store_name)
                target = ns.GetFolderFromID(folder.entry_id, str(store.StoreID))
                count = int(target.Items.Count)
                table = target.GetTable()
                for name in (PR_MESSAGE_SIZE, "ReceivedTime"):
                    table.Columns.Add(name)
                    columns[name] = int(table.Columns.Count) - 1
            until = time.monotonic() + WALK_STEP_S
            while not table.EndOfTable:
                rows = table.GetArray(MEASURE_BATCH_SIZE)
                if not rows:
                    break
                for row in rows:
                    rows_read += 1
                    size += int(row[columns[PR_MESSAGE_SIZE]] or 0)
                    date = _local_iso(row[columns["ReceivedTime"]])
                    if date:
                        oldest = min(oldest or date, date)
                        newest = max(newest, date)
                if time.monotonic() > until:
                    return True
            return False

        while self._worker.submit(_run, timeout=60.0):
            if should_stop():
                return
        folder.items, folder.size_bytes, folder.oldest, folder.newest = max(rows_read, count), size, oldest, newest

    def remove_empty_folder(self, store_name: str, folder: FolderStat) -> None:
        if folder.protected or not folder.entry_id:
            raise ValueError(folder.protected or "Outlook does not identify this folder.")

        def _run(app: Any, ns: Any) -> None:
            store = self._find_store(ns, store_name)
            target = ns.GetFolderFromID(folder.entry_id, str(store.StoreID))
            if escape_folder_name(str(target.Name)) != folder.path.rsplit("/", 1)[-1]:
                raise ValueError("The folder was renamed. Scan again.")
            # Checked in the same call that deletes, so no mail can arrive in between through this app
            if int(target.Items.Count) != 0:
                raise ValueError("The folder is no longer empty.")
            if int(target.Folders.Count) != 0:
                raise ValueError("The folder has subfolders.")
            target.Delete()

        self._worker.submit(_run, timeout=30.0)

    def find_store_use(self, store_name: str, should_stop: Callable[[], bool]) -> str:
        stack: Optional[list[tuple[Any, str]]] = None

        def _run(app: Any, ns: Any) -> Optional[str]:
            nonlocal stack
            if stack is None:
                store = self._find_store(ns, store_name)
                if use := _delivery_use(ns, store):
                    return use
                stack = [(store.GetRootFolder(), "")]
            return _next_used_folder(stack, time.monotonic() + WALK_STEP_S)

        while (use := self._worker.submit(_run, timeout=60.0)) is None:
            if should_stop():
                return "Not checked completely."
        return use

    def detach_empty_store(self, store_name: str) -> None:
        def _run(app: Any, ns: Any) -> None:
            store = self._find_store(ns, store_name)
            root = store.GetRootFolder()
            # In the same call as the removal, so nothing can be filed there in between through this app
            use = _delivery_use(ns, store) or _next_used_folder([(root, "")], None)
            if use:
                raise ValueError(use)
            # What still refers to the file would keep it locked
            self._header_cursor = None
            self._move_targets.clear()
            ns.RemoveStore(root)

        self._worker.submit(_run, timeout=60.0)

    def recycle_store_file(self, file_path: str) -> None:
        recycle_file(file_path)

    def mail_is_in_folder(self, entry_id: str, store_id: str, folder: FolderStat) -> bool:
        def _run(app: Any, ns: Any) -> bool:
            try:
                parent = ns.GetItemFromID(entry_id, store_id).Parent
            except Exception:
                return False  # deleted for good
            return bool(folder.entry_id) and str(parent.EntryID) == folder.entry_id

        return bool(self._worker.submit(_run, timeout=30.0))

    def iter_folder_headers(
        self, store_name: str, folder_path: str, start: int, count: int
    ) -> tuple[list[MailHeader], bool]:
        key = (store_name.strip().casefold(), normalize_folder_path(folder_path).casefold())

        def _run(app: Any, ns: Any) -> tuple[list[MailHeader], bool]:
            store = self._find_store(ns, store_name)
            cached, self._header_cursor = self._header_cursor, None
            cursor = cached[1] if cached and cached[0] == key and cached[1].position == start and start else None
            batch = None
            if cursor is not None:
                try:
                    batch = cursor.read(start, count)
                except Exception:
                    # Outlook dropped the table (restart, store reconnect): open it again at the same row
                    cursor = None
            if cursor is None or batch is None:
                cursor = _HeaderCursor(store, folder_path)
                batch = cursor.read(start, count)
            rows, more = batch
            if more:
                self._header_cursor = (key, cursor)
            store_id = str(store.StoreID)
            display_name = str(store.DisplayName)
            headers = [_row_to_header(cursor, row, display_name, store_id) for row in rows]
            return [h for h in headers if h is not None], more

        return self._worker.submit(_run, timeout=60.0)

    def restore_moved_mail(
        self, new_entry_id: str, new_store_id: str, old_store_id: str, old_folder_path: str
    ) -> None:
        def _run(app: Any, ns: Any) -> None:
            origin = next((st for st in ns.Stores if old_store_id and str(st.StoreID) == old_store_id), None)
            if origin is None:
                raise ValueError("its original store is not open in Outlook; open it and undo again")
            item = (
                ns.GetItemFromID(new_entry_id, new_store_id) if new_store_id else ns.GetItemFromID(new_entry_id)
            )
            folder, _ = _resolve_folder(origin, old_folder_path, create_missing=True)
            item.Move(folder)

        self._worker.submit(_run, timeout=30.0)

    def attach_existing_store(self, file_path: str, fallback_name: str = "") -> StoreHealthInfo:
        abs_path = os.path.abspath(file_path)
        if not os.path.isfile(abs_path):
            raise FileNotFoundError(f"PST file not found: {abs_path}")
        wanted = os.path.normcase(abs_path)

        def _run(app: Any, ns: Any) -> StoreHealthInfo:
            def _by_path() -> Any:
                for store in ns.Stores:
                    path = str(getattr(store, "FilePath", "") or "")
                    if path and os.path.normcase(os.path.abspath(path)) == wanted:
                        return store
                return None

            store = _by_path()
            if store is None:
                before = {str(st.StoreID) for st in ns.Stores}
                ns.AddStore(abs_path)
                # Outlook may report the path differently (mapped drive), so also accept the store that just appeared
                store = _by_path() or next((st for st in ns.Stores if str(st.StoreID) not in before), None)
            if store is None:
                raise RuntimeError(f"Outlook did not open the PST file: {abs_path}")
            size_bytes = os.path.getsize(abs_path)
            return StoreHealthInfo(
                name=str(store.DisplayName),
                store_id=str(store.StoreID),
                file_path=abs_path,
                store_type="pst",
                size_bytes=size_bytes,
                size_gb=round(size_bytes / (1024**3), 2),
            )

        return self._worker.submit(_run, timeout=30.0)


def _row_to_header(cursor: _HeaderCursor, row: Any, store_name: str, store_id: str) -> Optional[MailHeader]:
    def text(name: str) -> str:
        return str(cursor.value(row, name) or "").strip()

    message_class = text("MessageClass").upper()
    if message_class != "IPM.NOTE" and not message_class.startswith("IPM.NOTE."):
        return None
    entry_id = text("EntryID")
    if not entry_id or int(cursor.value(row, PR_MESSAGE_FLAGS) or 0) & MSGFLAG_UNSENT:
        return None
    message_id = text(PR_INTERNET_MESSAGE_ID)
    smtp, raw = text(PR_SENDER_SMTP_ADDRESS).lower(), text(PR_SENDER_EMAIL_ADDRESS).lower()
    return MailHeader(
        entry_id=entry_id,
        store_id=store_id,
        store_name=store_name,
        folder_path=cursor.real_path,
        archive_path=cursor.archive_path,
        subject=text("Subject"),
        sender_email=smtp or raw,
        sent_at=_local_iso(cursor.value(row, "SentOn")),
        received_at=_local_iso(cursor.value(row, "ReceivedTime")),
        size_bytes=int(cursor.value(row, PR_MESSAGE_SIZE) or 0),
        sender_name=text("SenderName"),
        has_attachment=bool(cursor.value(row, PR_HASATTACH)),
        message_id=message_id if len(message_id) < TABLE_TEXT_LIMIT - 1 else "",
    )
