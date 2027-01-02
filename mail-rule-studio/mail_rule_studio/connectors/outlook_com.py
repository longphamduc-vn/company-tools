"""Windows Outlook Classic COM connector with a Dedicated STA Worker Thread.

Works 100% locally with zero Cloud API / OAuth / IT permissions.
Supports IMAP, POP3, and Exchange accounts configured inside Outlook Classic plus all local .pst stores.
"""

from __future__ import annotations

import email.parser
import os
import queue
import shutil
import sys
import tempfile
import threading
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeoutError
from pathlib import Path
from typing import Any, Callable, Optional

from ..core.conflict_detector import compile_native_rules_plan
from ..core.models import (
    ActionConfig,
    MailAttachmentInfo,
    MailDetail,
    MailMessage,
    RescuedOutlookRule,
    RulesDocument,
    StoreHealthInfo,
)
from ..core.store_manager import find_scanpst_hint
from ..core.yaml_store import iter_tree, normalize_folder_path, rule_display_label
from .base import MailConnector, OperationPendingError

OL_FOLDER_INBOX = 6
OL_STORE_UNICODE = 2
OL_RULE_RECEIVE = 0
OL_MSG_UNICODE = 9
PR_SMTP_ADDRESS = "http://schemas.microsoft.com/mapi/proptag/0x39FE001E"
PR_SENDER_SMTP_ADDRESS = "http://schemas.microsoft.com/mapi/proptag/0x5D01001F"
PR_SENDER_EMAIL_ADDRESS = "http://schemas.microsoft.com/mapi/proptag/0x0C1F001F"
PR_HASATTACH = "http://schemas.microsoft.com/mapi/proptag/0x0E1B000B"
PR_MESSAGE_FLAGS = "http://schemas.microsoft.com/mapi/proptag/0x0E070003"
PR_TRANSPORT_HEADERS = "http://schemas.microsoft.com/mapi/proptag/0x007D001F"
MSGFLAG_UNSENT = 0x00000008
DETAIL_BATCH_SIZE = 25
MRS_PREFIX = "[MRS:"


def _resolve_smtp_address(item: Any) -> str:
    """Resolve real SMTP sender email even for Exchange (EX) DN addresses."""
    try:
        email_type = str(getattr(item, "SenderEmailType", "") or "").upper()
        raw_addr = str(getattr(item, "SenderEmailAddress", "") or "").strip()
        if email_type == "EX":
            sender = getattr(item, "Sender", None)
            if sender is not None:
                try:
                    ex_user = sender.GetExchangeUser()
                    if ex_user is not None and ex_user.PrimarySmtpAddress:
                        return str(ex_user.PrimarySmtpAddress).strip().lower()
                except Exception:
                    pass
                try:
                    smtp = sender.PropertyAccessor.GetProperty(PR_SMTP_ADDRESS)
                    if smtp:
                        return str(smtp).strip().lower()
                except Exception:
                    pass
        return raw_addr.lower()
    except Exception:
        return ""


def _resolve_recipients(item: Any) -> tuple[list[str], list[str]]:
    to_list: list[str] = []
    cc_list: list[str] = []
    try:
        for rec in item.Recipients:
            addr = ""
            try:
                addr = str(rec.PropertyAccessor.GetProperty(PR_SMTP_ADDRESS) or "").strip().lower()
            except Exception:
                addr = str(getattr(rec, "Address", "") or "").strip().lower()
            if not addr:
                addr = str(getattr(rec, "Name", "") or "").strip().lower()
            if getattr(rec, "Type", 1) == 1:
                to_list.append(addr)
            elif getattr(rec, "Type", 1) == 2:
                cc_list.append(addr)
    except Exception:
        pass
    return to_list, cc_list


def _read_headers(item: Any) -> dict[str, str]:
    try:
        raw = str(item.PropertyAccessor.GetProperty(PR_TRANSPORT_HEADERS) or "")
    except Exception:
        return {}
    return {k: str(v) for k, v in email.parser.HeaderParser().parsestr(raw.lstrip()).items()}


def _folder_path_in_store(folder: Any) -> str:
    """Full path relative to the store root ('\\\\Store\\Projects\\A' -> 'Projects/A')."""
    full = str(getattr(folder, "FolderPath", "") or "")
    parts = [p for p in full.split("\\") if p]
    if len(parts) > 1:
        return "/".join(parts[1:])
    return str(getattr(folder, "Name", "") or "")


class _OutlookSTAWorker:
    """Dedicated Single-Threaded Apartment worker thread for safe pywin32 COM calls from FastAPI."""

    def __init__(self) -> None:
        self._queue: queue.Queue[tuple[Optional[Callable[[Any, Any], Any]], Optional[Future[Any]]]] = queue.Queue()
        self._thread = threading.Thread(target=self._loop, name="OutlookCOM-STA", daemon=True)
        self._started = False

    def start(self) -> None:
        if not self._started:
            self._started = True
            self._thread.start()

    def submit(self, fn: Callable[[Any, Any], Any], timeout: float = 30.0) -> Any:
        self.start()
        fut: Future[Any] = Future()
        self._queue.put((fn, fut))
        try:
            return fut.result(timeout=timeout)
        except FutureTimeoutError:
            if fut.done():
                return fut.result()
            if fut.cancel():
                # Still queued behind another call: it will never run
                raise TimeoutError("Outlook is busy; the operation was cancelled before it started.") from None
            raise OperationPendingError(fut) from None

    def stop(self) -> None:
        if self._started:
            self._queue.put((None, None))
            self._started = False

    def _loop(self) -> None:
        if sys.platform != "win32":
            while True:
                fn, fut = self._queue.get()
                if fn is None:
                    break
                if fut is not None and fut.set_running_or_notify_cancel():
                    fut.set_exception(RuntimeError("Outlook Classic COM chỉ chạy trên Windows."))
            return

        try:
            import pythoncom  # type: ignore[import-not-found]
            import win32com.client  # type: ignore[import-not-found]
        except ImportError as exc:
            while True:
                fn, fut = self._queue.get()
                if fn is None:
                    break
                if fut is not None and fut.set_running_or_notify_cancel():
                    fut.set_exception(RuntimeError(f"Thiếu thư viện pywin32: {exc}"))
            return

        pythoncom.CoInitialize()
        app = None
        ns = None
        try:
            while True:
                fn, fut = self._queue.get()
                if fn is None:
                    break
                if fut is not None and not fut.set_running_or_notify_cancel():
                    continue
                try:
                    if app is None or ns is None:
                        app = win32com.client.Dispatch("Outlook.Application")
                        ns = app.GetNamespace("MAPI")
                    result = fn(app, ns)
                    if fut is not None:
                        fut.set_result(result)
                except Exception as exc:
                    # Reset COM handle on RPC/disconnected errors so next call reconnects cleanly
                    app = None
                    ns = None
                    if fut is not None:
                        fut.set_exception(exc)
        finally:
            pythoncom.CoUninitialize()


class OutlookCOMConnector(MailConnector):
    """Connects locally to Microsoft Outlook Classic via COM (pywin32)."""

    name = "outlook_com"

    def __init__(self) -> None:
        self._worker = _OutlookSTAWorker()
        self._move_warning = ""

    def close(self) -> None:
        self._worker.stop()

    def get_status(self) -> dict[str, Any]:
        if sys.platform != "win32":
            return {
                "connector": "outlook_com",
                "connected": False,
                "mode_label": "Outlook Classic (Windows only)",
                "error": "Not running on Windows.",
            }
        try:
            def _probe(app: Any, ns: Any) -> dict[str, Any]:
                stores_count = ns.Stores.Count
                default_name = ""
                primary_smtp = ""
                try:
                    default_name = str(ns.DefaultStore.DisplayName)
                except Exception:
                    pass
                try:
                    if ns.Accounts.Count >= 1:
                        primary_smtp = str(getattr(ns.Accounts.Item(1), "SmtpAddress", "") or "").strip().lower()
                except Exception:
                    pass
                if not primary_smtp and "@" in default_name:
                    primary_smtp = default_name.strip().lower()
                return {
                    "connector": "outlook_com",
                    "connected": True,
                    "mode_label": f"Outlook Classic COM ({default_name or 'Connected'})",
                    "outlook_version": str(getattr(app, "Version", "")),
                    "stores_count": int(stores_count),
                    "primary_smtp": primary_smtp,
                }

            return self._worker.submit(_probe, timeout=15.0)
        except Exception as exc:
            return {
                "connector": "outlook_com",
                "connected": False,
                "mode_label": "Outlook Classic (Disconnected)",
                "error": str(exc),
            }

    @staticmethod
    def _find_store(ns: Any, store_name: str) -> Any:
        target = store_name.strip().lower()
        for store in ns.Stores:
            if str(store.DisplayName).strip().lower() == target:
                return store
        for store in ns.Stores:
            try:
                fp = str(getattr(store, "FilePath", "") or "").strip().lower()
                if fp and fp == target:
                    return store
            except Exception:
                pass
        raise ValueError(f"Store '{store_name}' not found in Outlook.")

    @staticmethod
    def _find_folder(root_folder: Any, folder_path: str, create_missing: bool = False) -> Any:
        norm = normalize_folder_path(folder_path)
        if not norm:
            return root_folder
        current = root_folder
        for part in norm.split("/"):
            matched = None
            for sub in current.Folders:
                if str(sub.Name).strip().lower() == part.lower():
                    matched = sub
                    break
            if matched is None:
                if create_missing:
                    matched = current.Folders.Add(part)
                else:
                    raise ValueError(f"Folder '{part}' not found in path '{norm}'.")
            current = matched
        return current

    @staticmethod
    def _mail_item_to_model(item: Any, store_name: str, store_id: str, folder_path: str) -> Optional[MailMessage]:
        # Only MailItem (Class == 43)
        if getattr(item, "Class", None) != 43:
            return None
        to_list, cc_list = _resolve_recipients(item)
        attachments: list[str] = []
        try:
            for att in item.Attachments:
                attachments.append(str(getattr(att, "FileName", "attachment")))
        except Exception:
            pass
        received_raw = getattr(item, "ReceivedTime", "")
        received_str = received_raw.strftime("%Y-%m-%d %H:%M") if hasattr(received_raw, "strftime") else str(received_raw)
        cats = [c.strip() for c in str(getattr(item, "Categories", "") or "").split(",") if c.strip()]
        body = str(getattr(item, "Body", "") or "")
        return MailMessage(
            entry_id=str(item.EntryID),
            store_id=store_id,
            store_name=store_name,
            folder_path=folder_path,
            subject=str(getattr(item, "Subject", "") or "(Không tiêu đề)"),
            sender_name=str(getattr(item, "SenderName", "") or ""),
            sender_email=_resolve_smtp_address(item),
            to=to_list,
            cc=cc_list,
            received_at=received_str,
            body_preview=body[:400].strip(),
            body_text=body,
            headers=_read_headers(item),
            has_attachment=bool(attachments),
            attachments=attachments,
            is_read=not bool(getattr(item, "UnRead", True)),
            categories=cats,
        )

    def list_stores(self) -> list[StoreHealthInfo]:
        def _run(app: Any, ns: Any) -> list[StoreHealthInfo]:
            default_id = ""
            try:
                default_id = str(ns.DefaultStore.StoreID)
            except Exception:
                pass

            results: list[StoreHealthInfo] = []
            for store in ns.Stores:
                name = str(getattr(store, "DisplayName", "(Unknown Store)"))
                store_id = str(getattr(store, "StoreID", ""))
                file_path = ""
                try:
                    file_path = str(getattr(store, "FilePath", "") or "")
                except Exception:
                    file_path = ""

                low_fp = file_path.lower()
                if low_fp.endswith(".pst"):
                    store_type = "pst"
                elif low_fp.endswith(".ost"):
                    store_type = "imap" if getattr(store, "ExchangeStoreType", 0) == 0 else "exchange"
                else:
                    store_type = "exchange"

                size_bytes = 0
                if file_path and os.path.exists(file_path):
                    try:
                        size_bytes = os.path.getsize(file_path)
                    except OSError:
                        size_bytes = 0

                status = "ok"
                error_msg = None
                scanpst = None
                is_default = bool(default_id and store_id == default_id)
                native_ok = False
                try:
                    root = store.GetRootFolder()
                    _ = root.Folders.Count
                except Exception as exc:
                    status = "error"
                    error_msg = f"Cannot open store root folder: {exc}"
                    scanpst = find_scanpst_hint()

                # Only probe GetRules() on the Default Store for speed and stability with multiple PSTs
                if status == "ok" and is_default:
                    try:
                        _ = store.GetRules()
                        native_ok = True
                    except Exception:
                        native_ok = False

                results.append(
                    StoreHealthInfo(
                        name=name,
                        store_id=store_id,
                        file_path=file_path,
                        store_type=store_type,
                        size_bytes=size_bytes,
                        size_gb=round(size_bytes / (1024**3), 2) if size_bytes else 0.0,
                        status=status,  # type: ignore[arg-type]
                        is_default=is_default,
                        native_rules_supported=native_ok,
                        error_message=error_msg,
                        scanpst_hint=scanpst,
                    )
                )
            # Keep Default Store at the top of the list for clarity
            results.sort(key=lambda s: (0 if s.is_default else 1, s.name.lower()))
            return results

        return self._worker.submit(_run, timeout=30.0)

    def list_source_folders(self) -> list[dict[str, str]]:
        def _run(app: Any, ns: Any) -> list[dict[str, str]]:
            default_id = ""
            try:
                default_id = str(ns.DefaultStore.StoreID)
            except Exception:
                pass

            default_entries: list[dict[str, str]] = []
            other_entries: list[dict[str, str]] = []

            for store in ns.Stores:
                sname = str(store.DisplayName)
                sid = str(getattr(store, "StoreID", ""))
                is_default = bool(default_id and sid == default_id)
                inbox_name = ""
                try:
                    inbox = store.GetDefaultFolder(OL_FOLDER_INBOX)
                    inbox_name = str(inbox.Name)
                except Exception:
                    try:
                        root = store.GetRootFolder()
                        for sub in root.Folders:
                            if str(sub.Name).lower() in ("inbox", "hộp thư đến"):
                                inbox_name = str(sub.Name)
                                break
                    except Exception:
                        pass

                if not inbox_name:
                    continue

                file_path = ""
                try:
                    file_path = str(getattr(store, "FilePath", "") or "")
                except Exception:
                    file_path = ""

                entry = {
                    "store": sname,
                    "path": inbox_name,
                    "file_path": file_path,
                    "label": f"{sname} / {inbox_name}" + (" (Default)" if is_default else ""),
                }
                if is_default:
                    default_entries.append(entry)
                else:
                    other_entries.append(entry)

            # Fallback if default store wasn't matched via StoreID
            if not default_entries:
                try:
                    def_inbox = ns.GetDefaultFolder(OL_FOLDER_INBOX)
                    def_store = str(def_inbox.Store.DisplayName)
                    def_path = str(def_inbox.Name)
                    def_fp = ""
                    try:
                        def_fp = str(getattr(def_inbox.Store, "FilePath", "") or "")
                    except Exception:
                        pass
                    default_entries.append(
                        {
                            "store": def_store,
                            "path": def_path,
                            "file_path": def_fp,
                            "label": f"{def_store} / {def_path} (Default)",
                        }
                    )
                    other_entries = [e for e in other_entries if e["store"].lower() != def_store.lower()]
                except Exception:
                    pass

            return [*default_entries, *other_entries]

        return self._worker.submit(_run, timeout=20.0)

    @staticmethod
    def _fetch_folder_via_table(
        folder: Any,
        store_name: str,
        store_id: str,
        folder_path: str,
        limit: int,
    ) -> list[MailMessage]:
        """Ultra-fast Outlook MAPI Table reader (1 COM call via GetArray, ~100x faster than MailItem loop)."""
        table = folder.GetTable()
        col_index: dict[str, int] = {}
        for i in range(1, int(table.Columns.Count) + 1):
            col_index[str(table.Columns.Item(i).Name)] = i - 1

        extra_cols = [
            "SenderName",
            "ReceivedTime",
            "UnRead",
            "Categories",
            "To",
            "CC",
            PR_SENDER_SMTP_ADDRESS,
            PR_SENDER_EMAIL_ADDRESS,
            PR_HASATTACH,
        ]
        for col in extra_cols:
            if col not in col_index:
                try:
                    table.Columns.Add(col)
                    col_index[col] = int(table.Columns.Count) - 1
                except Exception:
                    pass

        try:
            table.Sort("[ReceivedTime]", True)
        except Exception:
            pass

        rows = table.GetArray(limit + 30)
        if not rows:
            return []

        def _get(row: Any, name: str, default: Any = "") -> Any:
            idx = col_index.get(name)
            if idx is None or idx >= len(row):
                return default
            val = row[idx]
            return default if val is None else val

        def _split_recips(raw: Any) -> list[str]:
            text = str(raw or "").strip()
            if not text:
                return []
            return [p.strip().lower() for p in text.replace(",", ";").split(";") if p.strip()]

        results: list[MailMessage] = []
        for row in rows:
            if len(results) >= limit:
                break
            msg_cls = str(_get(row, "MessageClass", "IPM.Note") or "")
            if msg_cls and not msg_cls.upper().startswith("IPM.NOTE"):
                continue

            entry_id = str(_get(row, "EntryID", "") or "")
            if not entry_id:
                continue

            smtp_1 = str(_get(row, PR_SENDER_SMTP_ADDRESS, "") or "").strip().lower()
            smtp_2 = str(_get(row, PR_SENDER_EMAIL_ADDRESS, "") or "").strip().lower()
            sender_email = smtp_1 if "@" in smtp_1 else (smtp_2 if "@" in smtp_2 else (smtp_1 or smtp_2))

            received_raw = _get(row, "ReceivedTime", "")
            received_str = (
                received_raw.strftime("%Y-%m-%d %H:%M")
                if hasattr(received_raw, "strftime")
                else str(received_raw or "")
            )
            cats = [c.strip() for c in str(_get(row, "Categories", "") or "").split(",") if c.strip()]

            results.append(
                MailMessage(
                    entry_id=entry_id,
                    store_id=store_id,
                    store_name=store_name,
                    folder_path=folder_path,
                    subject=str(_get(row, "Subject", "") or "(No Subject)"),
                    sender_name=str(_get(row, "SenderName", "") or sender_email),
                    sender_email=sender_email,
                    to=_split_recips(_get(row, "To", "")),
                    cc=_split_recips(_get(row, "CC", "")),
                    received_at=received_str,
                    body_preview="",
                    has_attachment=bool(_get(row, PR_HASATTACH, False)),
                    attachments=[],
                    is_read=not bool(_get(row, "UnRead", True)),
                    categories=cats,
                    details_loaded=False,
                )
            )
        return results

    def load_mail_details(self, mails: list[MailMessage]) -> dict[str, MailMessage]:
        loaded: dict[str, MailMessage] = {}
        # Small batches keep the single COM thread responsive for other requests
        for start in range(0, len(mails), DETAIL_BATCH_SIZE):
            batch = mails[start : start + DETAIL_BATCH_SIZE]

            def _run(app: Any, ns: Any, batch: list[MailMessage] = batch) -> dict[str, MailMessage]:
                out: dict[str, MailMessage] = {}
                for m in batch:
                    try:
                        item = ns.GetItemFromID(m.entry_id, m.store_id) if m.store_id else ns.GetItemFromID(m.entry_id)
                        full = self._mail_item_to_model(item, m.store_name, m.store_id, m.folder_path)
                    except Exception:
                        continue
                    if full is not None:
                        out[m.entry_id] = full
                return out

            loaded.update(self._worker.submit(_run, timeout=60.0))
        return loaded

    def fetch_mails(
        self,
        source_store: str = "",
        source_path: str = "Inbox",
        limit: int = 100,
        fallback_to_default_inbox: bool = True,
    ) -> list[MailMessage]:
        def _run(app: Any, ns: Any) -> list[MailMessage]:
            resolved_path = source_path or "Inbox"
            folder = None
            store = None

            if source_store:
                try:
                    store = self._find_store(ns, source_store)
                    root = store.GetRootFolder()
                    if normalize_folder_path(resolved_path).lower() in ("", "inbox", "hộp thư đến"):
                        try:
                            folder = store.GetDefaultFolder(OL_FOLDER_INBOX)
                            resolved_path = str(folder.Name)
                        except Exception:
                            folder = self._find_folder(root, resolved_path)
                    else:
                        folder = self._find_folder(root, resolved_path)
                except ValueError:
                    if not fallback_to_default_inbox:
                        return []
                    # Missing/renamed source store -> fall back safely to Outlook Default Inbox
                    folder = ns.GetDefaultFolder(OL_FOLDER_INBOX)
                    store = folder.Store
                    resolved_path = str(folder.Name)
            else:
                folder = ns.GetDefaultFolder(OL_FOLDER_INBOX)
                store = folder.Store
                resolved_path = str(folder.Name)

            sname = str(store.DisplayName)
            sid = str(store.StoreID)

            # Fast path: MAPI GetTable() + GetArray() (returns in ~0.1-0.3s, never hangs on Exchange/IMAP!)
            try:
                return self._fetch_folder_via_table(folder, sname, sid, resolved_path, limit=limit)
            except Exception:
                pass

            # Fallback path: classic Items iteration
            items = folder.Items
            try:
                items.Sort("[ReceivedTime]", True)
            except Exception:
                pass

            results: list[MailMessage] = []
            count = min(int(items.Count), limit)
            for idx in range(1, count + 1):
                try:
                    mail = self._mail_item_to_model(items.Item(idx), sname, sid, resolved_path)
                    if mail is not None:
                        results.append(mail)
                except Exception:
                    continue
            return results

        return self._worker.submit(_run, timeout=30.0)

    def get_mail_detail(self, entry_id: str, store_id: str = "") -> MailDetail:
        def _run(app: Any, ns: Any) -> MailDetail:
            item = ns.GetItemFromID(entry_id, store_id) if store_id else ns.GetItemFromID(entry_id)
            parent = getattr(item, "Parent", None)
            store = getattr(parent, "Store", None) if parent is not None else None
            store_name = str(getattr(store, "DisplayName", "") or "")
            resolved_sid = str(getattr(store, "StoreID", "") or store_id)
            folder_path = (_folder_path_in_store(parent) if parent is not None else "") or "Inbox"

            to_list, cc_list = _resolve_recipients(item)
            atts: list[MailAttachmentInfo] = []
            try:
                for att in item.Attachments:
                    fname = str(getattr(att, "FileName", None) or getattr(att, "DisplayName", "attachment"))
                    fsize = 0
                    try:
                        fsize = int(getattr(att, "Size", 0) or 0)
                    except Exception:
                        fsize = 0
                    atts.append(MailAttachmentInfo(name=fname, size_bytes=fsize))
            except Exception:
                pass

            received_raw = getattr(item, "ReceivedTime", "")
            received_str = (
                received_raw.strftime("%Y-%m-%d %H:%M")
                if hasattr(received_raw, "strftime")
                else str(received_raw or "")
            )
            cats = [c.strip() for c in str(getattr(item, "Categories", "") or "").split(",") if c.strip()]
            body_text = str(getattr(item, "Body", "") or "")
            body_html = ""
            try:
                body_html = str(getattr(item, "HTMLBody", "") or "")
            except Exception:
                body_html = ""

            return MailDetail(
                entry_id=str(getattr(item, "EntryID", entry_id)),
                store_id=resolved_sid,
                store_name=store_name,
                folder_path=folder_path,
                subject=str(getattr(item, "Subject", "") or "(No Subject)"),
                sender_name=str(getattr(item, "SenderName", "") or ""),
                sender_email=_resolve_smtp_address(item),
                to=to_list,
                cc=cc_list,
                received_at=received_str,
                body_text=body_text,
                body_html=body_html,
                has_attachment=bool(atts),
                attachments=atts,
                is_read=not bool(getattr(item, "UnRead", True)),
                categories=cats,
            )

        return self._worker.submit(_run, timeout=20.0)

    def open_mail_in_client(self, entry_id: str, store_id: str = "") -> bool:
        def _run(app: Any, ns: Any) -> bool:
            item = ns.GetItemFromID(entry_id, store_id) if store_id else ns.GetItemFromID(entry_id)
            item.Display(False)
            return True

        return bool(self._worker.submit(_run, timeout=15.0))

    def grab_selected_mails(self) -> list[MailMessage]:
        def _run(app: Any, ns: Any) -> list[MailMessage]:
            explorer = app.ActiveExplorer()
            if explorer is None:
                return []
            sel = explorer.Selection
            results: list[MailMessage] = []
            for idx in range(1, int(sel.Count) + 1):
                try:
                    item = sel.Item(idx)
                    parent = item.Parent
                    store = parent.Store
                    mail = self._mail_item_to_model(
                        item,
                        str(store.DisplayName),
                        str(store.StoreID),
                        _folder_path_in_store(parent),
                    )
                    if mail is not None:
                        results.append(mail)
                except Exception:
                    continue
            return results

        return self._worker.submit(_run, timeout=20.0)

    def list_store_folder_tree(self, store_name: str, max_depth: int = 6) -> list[str]:
        skip_system = {
            "deleted items",
            "sent items",
            "outbox",
            "drafts",
            "junk email",
            "junk e-mail",
            "search folders",
            "sync issues",
            "calendar",
            "contacts",
            "tasks",
            "notes",
            "journal",
            "rss feeds",
            "conversation action settings",
            "quick step settings",
        }

        def _walk(folder: Any, prefix: str, depth: int, acc: list[str]) -> None:
            if depth > max_depth:
                return
            for sub in folder.Folders:
                name = str(sub.Name).strip()
                if depth == 1 and name.lower() in skip_system:
                    continue
                path = f"{prefix}/{name}" if prefix else name
                acc.append(path)
                _walk(sub, path, depth + 1, acc)

        def _run(app: Any, ns: Any) -> list[str]:
            store = self._find_store(ns, store_name)
            root = store.GetRootFolder()
            acc: list[str] = []
            _walk(root, "", 1, acc)
            return acc

        return self._worker.submit(_run, timeout=30.0)

    def create_and_mount_store(self, display_name: str, file_path: str) -> StoreHealthInfo:
        abs_path = str(Path(file_path).resolve())
        Path(abs_path).parent.mkdir(parents=True, exist_ok=True)

        def _run(app: Any, ns: Any) -> StoreHealthInfo:
            # Check if already mounted
            norm_abs = os.path.normcase(abs_path)
            target_store = None
            for store in ns.Stores:
                fp = str(getattr(store, "FilePath", "") or "")
                if fp and os.path.normcase(os.path.abspath(fp)) == norm_abs:
                    target_store = store
                    break

            if target_store is None:
                ns.AddStoreEx(abs_path, OL_STORE_UNICODE)
                for store in ns.Stores:
                    fp = str(getattr(store, "FilePath", "") or "")
                    if fp and os.path.normcase(os.path.abspath(fp)) == norm_abs:
                        target_store = store
                        break
                # Fallback: match by basename if Outlook normalized the path differently
                if target_store is None:
                    base_low = os.path.basename(abs_path).lower()
                    for store in ns.Stores:
                        fp = str(getattr(store, "FilePath", "") or "")
                        if fp and os.path.basename(fp).lower() == base_low:
                            target_store = store
                            break

            if target_store is None:
                raise RuntimeError(f"AddStoreEx was called, but the mounted PST could not be located: {abs_path}")

            # Set user-friendly display name on PST root folder
            resolved_name = display_name
            try:
                root = target_store.GetRootFolder()
                if str(root.Name).strip() != display_name:
                    root.Name = display_name
                resolved_name = str(getattr(target_store, "DisplayName", "") or display_name)
            except Exception:
                resolved_name = str(getattr(target_store, "DisplayName", "") or display_name)

            size_bytes = os.path.getsize(abs_path) if os.path.exists(abs_path) else 0
            return StoreHealthInfo(
                name=resolved_name,
                store_id=str(target_store.StoreID),
                file_path=abs_path,
                store_type="pst",
                size_bytes=size_bytes,
                size_gb=round(size_bytes / (1024**3), 2),
                status="ok",
                is_active=True,
            )

        return self._worker.submit(_run, timeout=30.0)

    def ensure_folder_path(self, store_name: str, folder_path: str, root_subfolder: str = "") -> str:
        full = normalize_folder_path(f"{root_subfolder}/{folder_path}" if root_subfolder else folder_path)

        def _run(app: Any, ns: Any) -> str:
            store = self._find_store(ns, store_name)
            root = store.GetRootFolder()
            self._find_folder(root, full, create_missing=True)
            return full

        return self._worker.submit(_run, timeout=20.0)

    def move_mail(
        self,
        mail: MailMessage,
        target_store_name: str,
        target_folder_path: str,
        actions: ActionConfig,
        root_subfolder: str = "",
    ) -> tuple[str, str, str]:
        full = normalize_folder_path(f"{root_subfolder}/{target_folder_path}" if root_subfolder else target_folder_path)

        self._move_warning = ""

        def _apply_post_actions_safely(msg_item: Any) -> None:
            # The mail has already moved: raising here would lose the record needed to undo it
            try:
                _apply_post_actions(msg_item)
            except Exception as exc:
                self._move_warning = f"Mail was moved, but flag/category/read state failed: {exc}"

        def _apply_post_actions(msg_item: Any) -> None:
            changed = False
            if actions.mark_read and getattr(msg_item, "UnRead", False):
                msg_item.UnRead = False
                changed = True
            if actions.flag:
                try:
                    msg_item.FlagStatus = 2  # olFlagMarked
                    changed = True
                except Exception:
                    pass
            if actions.category:
                existing = [c.strip() for c in str(getattr(msg_item, "Categories", "") or "").split(",") if c.strip()]
                if actions.category not in existing:
                    existing.append(actions.category)
                    msg_item.Categories = ", ".join(existing)
                    changed = True
            if changed:
                msg_item.Save()

        def _copy_without_draft(ns: Any, src_item: Any, target_folder: Any) -> Any:
            """Copy a received email cleanly without Outlook IMAP's [Draft] (MSGFLAG_UNSENT) bug.

            Outlook's `MailItem.Copy()` inside an IMAP .ost folder creates an unsent draft copy.
            Exporting to a temporary Unicode .msg (olMSGUnicode=9) and importing via OpenSharedItem
            preserves Sent=True, Sender, ReceivedTime, HTMLBody, and attachments with zero [Draft] flag.
            """
            tmp_dir = tempfile.mkdtemp(prefix="mrs_copy_")
            tmp_msg = os.path.join(tmp_dir, "copy.msg")
            try:
                src_item.SaveAs(tmp_msg, OL_MSG_UNICODE)
                shared = ns.OpenSharedItem(tmp_msg)
                try:
                    return shared.Move(target_folder)
                finally:
                    try:
                        shared.Close(1)  # olDiscard handle release
                    except Exception:
                        pass
            except Exception:
                # Fallback to Copy + Move + strip MSGFLAG_UNSENT bit if possible
                copied = src_item.Copy()
                moved = copied.Move(target_folder)
                try:
                    flags = int(moved.PropertyAccessor.GetProperty(PR_MESSAGE_FLAGS))
                    if flags & MSGFLAG_UNSENT:
                        moved.PropertyAccessor.SetProperty(PR_MESSAGE_FLAGS, flags & ~MSGFLAG_UNSENT)
                        moved.Save()
                except Exception:
                    pass
                return moved
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

        def _run(app: Any, ns: Any) -> tuple[str, str, str]:
            item = ns.GetItemFromID(mail.entry_id, mail.store_id) if mail.store_id else ns.GetItemFromID(mail.entry_id)
            target_store = self._find_store(ns, target_store_name)
            target_folder = self._find_folder(target_store.GetRootFolder(), full, create_missing=True)

            if actions.copy_instead:
                moved = _copy_without_draft(ns, item, target_folder)
                _apply_post_actions_safely(moved)
                return str(moved.EntryID), str(target_store.StoreID), full

            if actions.move_to_folder:
                # ALWAYS Move BEFORE modifying/saving so Outlook IMAP never re-saves source as [Draft]
                moved = item.Move(target_folder)
                _apply_post_actions_safely(moved)
                return str(moved.EntryID), str(target_store.StoreID), full

            _apply_post_actions(item)
            return str(item.EntryID), mail.store_id, mail.folder_path

        return self._worker.submit(_run, timeout=30.0)

    def pop_move_warning(self) -> str:
        warning, self._move_warning = self._move_warning, ""
        return warning

    def delete_copied_mail(self, entry_id: str, store_id: str) -> bool:
        def _run(app: Any, ns: Any) -> bool:
            item = ns.GetItemFromID(entry_id, store_id) if store_id else ns.GetItemFromID(entry_id)
            item.Delete()
            return True

        try:
            return bool(self._worker.submit(_run, timeout=30.0))
        except Exception:
            return False

    def undo_move(
        self,
        new_entry_id: str,
        new_store_id: str,
        old_store_id: str,
        old_folder_path: str,
    ) -> bool:
        def _run(app: Any, ns: Any) -> bool:
            item = (
                ns.GetItemFromID(new_entry_id, new_store_id)
                if new_store_id
                else ns.GetItemFromID(new_entry_id)
            )
            orig_store = None
            for st in ns.Stores:
                if str(st.StoreID) == old_store_id:
                    orig_store = st
                    break
            if orig_store is None:
                orig_store = ns.DefaultStore
            if normalize_folder_path(old_folder_path).lower() == "inbox":
                try:
                    dest = orig_store.GetDefaultFolder(OL_FOLDER_INBOX)
                except Exception:
                    dest = self._find_folder(orig_store.GetRootFolder(), old_folder_path, create_missing=True)
            else:
                dest = self._find_folder(orig_store.GetRootFolder(), old_folder_path, create_missing=True)
            item.Move(dest)
            return True

        try:
            return bool(self._worker.submit(_run, timeout=30.0))
        except Exception:
            return False

    def inspect_existing_native_rules(self) -> tuple[bool, str, list[RescuedOutlookRule]]:
        def _run(app: Any, ns: Any) -> tuple[bool, str, list[RescuedOutlookRule]]:
            try:
                rules = ns.DefaultStore.GetRules()
            except Exception as exc:
                return (
                    False,
                    f"Default store (often IMAP) does not expose Native Rules via COM ({exc}). "
                    "Use Local Rule Runner or scan folder trees from an old PST file instead.",
                    [],
                )

            rescued: list[RescuedOutlookRule] = []
            for idx in range(1, int(rules.Count) + 1):
                try:
                    rule = rules.Item(idx)
                    rname = str(getattr(rule, "Name", f"Rule {idx}"))
                    if rname.startswith(MRS_PREFIX):
                        continue
                    enabled = bool(getattr(rule, "Enabled", True))
                    senders: list[str] = []
                    subject_terms: list[str] = []
                    broken = False
                    broken_reason = ""
                    target_hint = ""

                    try:
                        from_cond = rule.Conditions.From
                        if from_cond.Enabled:
                            for rec in from_cond.Recipients:
                                senders.append(str(getattr(rec, "Address", "") or getattr(rec, "Name", "")).lower())
                    except Exception:
                        pass
                    try:
                        addr_cond = rule.Conditions.SenderAddress
                        if addr_cond.Enabled and addr_cond.Address:
                            senders.extend([str(a).lower() for a in addr_cond.Address])
                    except Exception:
                        pass
                    try:
                        subj_cond = rule.Conditions.Subject
                        if subj_cond.Enabled and subj_cond.Text:
                            subject_terms.extend([str(t) for t in subj_cond.Text])
                    except Exception:
                        pass
                    try:
                        move_act = rule.Actions.MoveToFolder
                        if move_act.Enabled:
                            fld = move_act.Folder
                            if fld is None:
                                broken = True
                                broken_reason = "Thư mục đích không còn tồn tại (PST cũ đã tháo/hỏng)."
                            else:
                                target_hint = str(getattr(fld, "FolderPath", fld.Name)).lstrip("\\").replace("\\", "/")
                    except Exception as exc:
                        broken = True
                        broken_reason = f"Lỗi truy cập thư mục đích: {exc}"

                    suggested = target_hint
                    if "/" in target_hint:
                        # Strip leading store name segment so it becomes a clean YAML tree path
                        suggested = target_hint.split("/", 1)[1]

                    rescued.append(
                        RescuedOutlookRule(
                            name=rname,
                            enabled=enabled,
                            broken=broken,
                            broken_reason=broken_reason,
                            senders=sorted(set(s for s in senders if s)),
                            subject_terms=subject_terms,
                            target_folder_hint=target_hint,
                            suggested_folder_path=suggested or rname,
                        )
                    )
                except Exception:
                    continue

            return True, f"Found {len(rescued)} existing Outlook rule(s).", rescued

        return self._worker.submit(_run, timeout=30.0)

    def sync_native_rules(
        self,
        doc: RulesDocument,
        target_store_name: str,
        root_subfolder: str = "",
        dry_run: bool = False,
        me_email: str = "",
    ) -> dict[str, Any]:
        plan = compile_native_rules_plan(doc, me_email=me_email, prefix=MRS_PREFIX)
        compiled_rules = plan["compiled_rules"]
        runner_only = plan["runner_only_rules"]

        def _run(app: Any, ns: Any) -> dict[str, Any]:
            try:
                rules = ns.DefaultStore.GetRules()
            except Exception as exc:
                return {
                    "supported": False,
                    "dry_run": dry_run,
                    "target_store": target_store_name,
                    "synced_count": 0,
                    "consolidated_conditions": plan["consolidated_conditions"],
                    "skipped_runner_only": plan["consolidated_conditions"] + len(runner_only),
                    "compiled_rules": compiled_rules,
                    "runner_only_rules": runner_only,
                    "message": (
                        f"Default account (often IMAP) does not support writing Native Outlook Rules ({exc}). "
                        "You can still use Local Rule Runner to filter mail into PST stores reliably."
                    ),
                }

            if dry_run:
                return {
                    "supported": True,
                    "dry_run": True,
                    "target_store": target_store_name,
                    "synced_count": len(compiled_rules),
                    "consolidated_conditions": plan["consolidated_conditions"],
                    "skipped_runner_only": len(runner_only),
                    "compiled_rules": compiled_rules,
                    "runner_only_rules": runner_only,
                    "message": (
                        f"[Preview] Consolidates {plan['consolidated_conditions']} condition(s) into "
                        f"{len(compiled_rules)} Native Outlook Rule(s) targeting '{target_store_name}'; "
                        f"{len(runner_only)} condition(s) run via Local Runner. {plan['precedence_warning']}"
                    ).strip(),
                }

            # Remove previously managed [MRS:...] rules so rebuild is clean & idempotent
            target_store = self._find_store(ns, target_store_name)
            to_remove = [
                str(rules.Item(i).Name)
                for i in range(1, int(rules.Count) + 1)
                if str(rules.Item(i).Name).startswith(MRS_PREFIX)
            ]
            for rname in to_remove:
                rules.Remove(rname)

            created: list[Any] = []
            errors: list[str] = []

            for c in compiled_rules:
                resolved_path = normalize_folder_path(
                    f"{root_subfolder}/{c['target_folder_path']}" if root_subfolder else c["target_folder_path"]
                )
                rule_name = c["rule_name"][:120]
                try:
                    conditions = [
                        ("SenderAddress", "Address", c["senders"]),
                        ("Subject", "Text", c["subject_terms"]),
                        ("Body", "Text", c["body_terms"]),
                        ("RecipientAddress", "Address", c["recipient_addrs"]),
                    ]
                    if not c["has_attachment"] and not any(values for _, _, values in conditions):
                        raise ValueError("rule has no condition and would match every mail")
                    target_folder = self._find_folder(target_store.GetRootFolder(), resolved_path, create_missing=True)
                    ol_rule = rules.Create(rule_name, OL_RULE_RECEIVE)
                    # Value first, then Enabled: Outlook rejects enabling an empty condition/action
                    for cond_name, attr, values in conditions:
                        if values:
                            cond = getattr(ol_rule.Conditions, cond_name)
                            setattr(cond, attr, values)
                            cond.Enabled = True
                    if c["has_attachment"]:
                        ol_rule.Conditions.HasAttachment.Enabled = True

                    actions = c["actions"]
                    if actions.get("move_to_folder", True):
                        ol_rule.Actions.MoveToFolder.Folder = target_folder
                        ol_rule.Actions.MoveToFolder.Enabled = True
                    if actions.get("mark_read"):
                        ol_rule.Actions.MarkAsRead.Enabled = True
                    # First match wins, exactly like the Local Rule Runner
                    ol_rule.Actions.Stop.Enabled = True
                    ol_rule.Enabled = True
                    created.append(ol_rule)
                except Exception as exc:
                    errors.append(f"{rule_name}: {exc}")

            if not errors:
                try:
                    # Rules.Create puts each new rule first, so the order must be set explicitly
                    for position, ol_rule in enumerate(created, start=1):
                        ol_rule.ExecutionOrder = position
                except Exception as exc:
                    errors.append(f"Could not set rule order: {exc}")

            if errors:
                # Nothing is saved: the rules already in Outlook stay exactly as they were
                return {
                    "supported": True,
                    "dry_run": False,
                    "target_store": target_store_name,
                    "synced_count": 0,
                    "consolidated_conditions": plan["consolidated_conditions"],
                    "skipped_runner_only": len(runner_only),
                    "compiled_rules": compiled_rules,
                    "runner_only_rules": runner_only,
                    "errors": errors,
                    "message": f"Native rules were NOT changed because of {len(errors)} error(s): {'; '.join(errors[:3])}",
                }

            created_count = len(created)
            rules.Save()
            return {
                "supported": True,
                "dry_run": False,
                "target_store": target_store_name,
                "synced_count": created_count,
                "consolidated_conditions": plan["consolidated_conditions"],
                "skipped_runner_only": len(runner_only),
                "compiled_rules": compiled_rules,
                "runner_only_rules": runner_only,
                "errors": errors,
                "message": (
                    f"Rebuilt {created_count} consolidated Native Outlook Rule(s) "
                    f"(from {plan['consolidated_conditions']} condition(s)) targeting '{target_store_name}'. {plan['precedence_warning']}"
                ).strip(),
            }

        return self._worker.submit(_run, timeout=45.0)
