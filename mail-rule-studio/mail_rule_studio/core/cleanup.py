"""Folder sizes of a store, and removal of empty folders, duplicate mail and empty archive PST files.

Only on explicit request. Mail is never deleted: a folder is removed only when it is empty at that very moment, and
extra copies of a mail are moved to a folder of the same file, which can be undone. Empty files go to the Recycle Bin.
"""

from __future__ import annotations

import os
import time
import uuid
from typing import TYPE_CHECKING, Any

from ..connectors.base import OperationPendingError
from .models import ActionConfig, FolderStat, MailHeader, StoreHealthInfo
from .year_split import MAX_CONSECUTIVE_FAILURES, SCAN_BATCH_SIZE, YearSplitJob, store_address
from .yaml_store import iter_tree, normalize_folder_path

if TYPE_CHECKING:
    from .workspace import MoveJob, WorkspaceManager

MAX_REPORTED_ERRORS = 50
IN_RULE_TREE = "This folder is in your rule tree."
DUPLICATES_FOLDER = "_Cleanup"
# Copies of one mail differ a little in size; a copy that lost its attachments differs more
SAME_SIZE_RATIO = 0.95
SHOWN_DUPLICATES = 300
# Outlook may keep a file locked for a while after closing it
RECYCLE_TRIES = 5
RECYCLE_WAIT_S = 1.0


def _short_errors(errors: list[str]) -> list[str]:
    hidden = len(errors) - MAX_REPORTED_ERRORS
    return [*errors[:MAX_REPORTED_ERRORS], f"... and {hidden} more."] if hidden > 0 else errors


def view_only_reason(store: StoreHealthInfo) -> str:
    """Why folders of this store are only shown, or "" when empty ones may be removed."""
    if store.store_type != "pst":
        return "This is a mailbox. Its folders are only shown here; remove folders in Outlook."
    if store.is_active:
        return "New mail is filed into this PST, so its folders are only shown here."
    return ""


def _parents(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


def summarise(folders: list[FolderStat], removable: bool) -> list[dict[str, Any]]:
    """One row per folder, with the totals of its branch. `empty` marks branches that may be removed."""
    rows: dict[str, dict[str, Any]] = {}
    for f in folders:
        rows[f.path] = {
            "path": f.path,
            "items": f.items,
            "size_bytes": f.size_bytes,
            "total_items": 0,
            "total_bytes": 0,
            "oldest": "",
            "newest": "",
            "note": f.error and f"Could not be read: {f.error}" or f.protected,
            "empty": removable,
        }
    for f in folders:
        keep = bool(f.items or f.protected or f.error)
        for path in [*_parents(f.path), f.path]:
            row = rows.get(path)
            if row is None:
                continue
            row["total_items"] += f.items
            row["total_bytes"] += f.size_bytes
            if f.oldest:
                row["oldest"] = min(row["oldest"] or f.oldest, f.oldest)
                row["newest"] = max(row["newest"], f.newest)
            if keep:
                row["empty"] = False
    return list(rows.values())


def find_duplicates(mails: list[MailHeader], kept_folders: set[str]) -> list[tuple[MailHeader, MailHeader]]:
    """(extra copy, copy that stays) for mails with the same Message-ID, subject and sent time.

    Mail in `kept_folders` always stays. Some systems reuse one Message-ID, so the ID alone is not enough.
    """
    groups: dict[tuple[str, str, str], list[MailHeader]] = {}
    for mail in mails:
        if mail.message_id and mail.sent_at:
            groups.setdefault((mail.message_id, mail.subject.casefold(), mail.sent_at), []).append(mail)
    found: list[tuple[MailHeader, MailHeader]] = []
    for copies in groups.values():
        if len(copies) < 2:
            continue
        largest = max(m.size_bytes for m in copies)
        # The complete copy in the most specific folder stays; the path only makes the choice repeatable
        ranked = sorted(
            copies,
            key=lambda m: (
                m.folder_path not in kept_folders,
                m.size_bytes < largest * SAME_SIZE_RATIO,
                -m.folder_path.count("/"),
                m.folder_path.casefold(),
            ),
        )
        staying = [m for m in ranked if m.folder_path in kept_folders] or ranked[:1]
        best = max(staying, key=lambda m: m.size_bytes)
        ids = {m.entry_id for m in staying}
        found.extend(
            (m, best) for m in ranked if m.entry_id not in ids and best.size_bytes >= m.size_bytes * SAME_SIZE_RATIO
        )
    return found


class CleanupManager:
    """Uses the jobs of the year split: only one of them may work in Outlook at a time."""

    def __init__(self, ws: "WorkspaceManager") -> None:
        self._ws = ws

    def _store(self, ref: str) -> tuple[StoreHealthInfo, str]:
        split = self._ws.year_split
        stores = split._stores(self._ws.get_connector())
        store = split._require_store(stores, ref)
        return store, store_address(store, stores)

    def _list_folders(self, job: YearSplitJob) -> list[FolderStat]:
        """All folders, with the ones of the rule tree protected in every store: rules may still file into them."""
        folders = job.connector.list_all_folders(job.store)
        root = self._ws.active_root_subfolder()
        in_tree: set[str] = set()
        for path, node, _, _ in iter_tree(self._ws.effective_doc()[0].tree):
            for name in (path, node.remapped_folder):
                if name:
                    in_tree.add(normalize_folder_path(name).casefold())
                    in_tree.add(normalize_folder_path(f"{root}/{name}").casefold())
        for folder in folders:
            if not folder.protected and folder.path.casefold() in in_tree:
                folder.protected = IN_RULE_TREE
        return folders

    # --- Sizes -------------------------------------------------------------

    def start_scan(self, store_ref: str) -> str:
        store, address = self._store(store_ref)
        job = YearSplitJob(
            job_id=uuid.uuid4().hex, kind="usage", connector=self._ws.get_connector(), store=address
        )
        return self._ws.year_split._start(job, lambda j: self._scan(j, store))

    def _scan(self, job: YearSplitJob, store: StoreHealthInfo) -> None:
        folders = self._list_folders(job)
        job.total = len(folders)
        for folder in folders:
            if job.cancel.is_set():
                return
            try:
                job.connector.measure_folder(job.store, folder, job.cancel.is_set)
            except TimeoutError:
                raise  # Outlook is stuck: every other folder would time out as well
            except Exception as exc:
                folder.error = str(exc) or type(exc).__name__
            job.processed += 1
        if job.cancel.is_set():
            return
        reason = view_only_reason(store)
        rows = summarise(folders, removable=not reason)
        job.result = {
            "store": store.name,
            "file_path": store.file_path,
            "file_bytes": store.size_bytes,
            "view_only": reason,
            "total_items": sum(f.items for f in folders),
            "total_bytes": sum(f.size_bytes for f in folders),
            "folders": rows,
        }

    # --- Empty folders -----------------------------------------------------

    def start_remove(self, scan_job_id: str, paths: list[str]) -> str:
        scan = self._ws.year_split.get_job(scan_job_id)
        if scan.kind != "usage" or scan.status != "done" or scan.result is None:
            raise ValueError("The scan has not finished. Wait for it, or scan again.")
        conn = self._ws.get_connector()
        if conn is not scan.connector:
            raise ValueError("The app switched to another mailbox after this scan. Scan again.")
        # The PST may have become the target for new mail since the scan
        store, _ = self._store(scan.result["file_path"] or scan.result["store"])
        reason = view_only_reason(store)
        if reason:
            raise ValueError(reason)
        allowed = {row["path"] for row in scan.result["folders"] if row["empty"]}
        unknown = sorted(set(paths) - allowed)
        if unknown:
            raise ValueError(f"Not an empty folder in this scan: {', '.join(unknown[:5])}.")
        wanted = {p for p in allowed for top in paths if p == top or p.startswith(f"{top}/")}
        if not wanted:
            raise ValueError("Choose at least one empty folder.")
        job = YearSplitJob(
            job_id=uuid.uuid4().hex, kind="cleanup", connector=conn, store=scan.store, total=len(wanted)
        )
        return self._ws.year_split._start(job, lambda j: self._remove(j, wanted))

    def _remove(self, job: YearSplitJob, wanted: set[str]) -> None:
        removed: list[str] = []
        errors: list[str] = []
        with self._ws.outlook_first():
            try:
                # Listed again: what Outlook protects and how folders are nested may have changed since the scan
                current = {f.path: f for f in self._list_folders(job)}
                # Deepest first, so that a parent is empty when its turn comes
                for path in sorted(wanted, key=lambda p: (-p.count("/"), p)):
                    if job.cancel.is_set():
                        break
                    job.processed += 1
                    folder = current.get(path)
                    if folder is None:
                        continue  # already gone
                    if folder.protected:
                        errors.append(f"{path}: {folder.protected}")
                        continue
                    try:
                        job.connector.remove_empty_folder(job.store, folder)
                        removed.append(path)
                    except OperationPendingError as exc:
                        errors.append(f"{path}: {exc} Stopped here.")
                        break
                    except Exception as exc:
                        errors.append(f"{path}: {exc}")
            finally:
                self._ws.forget_folder_lists()
                job.result = {"removed": removed, "errors": _short_errors(errors)}

    # --- Duplicate mail ----------------------------------------------------

    def start_find_duplicates(self, store_ref: str) -> str:
        store, address = self._store(store_ref)
        reason = view_only_reason(store)
        if reason:
            raise ValueError(f"{reason} Duplicates are only looked for in archive PST files.")
        job = YearSplitJob(
            job_id=uuid.uuid4().hex, kind="duplicates", connector=self._ws.get_connector(), store=address
        )
        return self._ws.year_split._start(job, lambda j: self._find_duplicates(j, store))

    def _find_duplicates(self, job: YearSplitJob, store: StoreHealthInfo) -> None:
        inside = f"{DUPLICATES_FOLDER}/".casefold()
        folders = [
            f
            for f in self._list_folders(job)
            if f.protected in ("", IN_RULE_TREE) and not f"{f.path}/".casefold().startswith(inside)
        ]
        job.total = len(folders)
        mails: list[MailHeader] = []
        warnings: list[str] = []
        for folder in folders:
            start, more = 0, True
            while more:
                if job.cancel.is_set():
                    return
                try:
                    batch, more = job.connector.iter_folder_headers(job.store, folder.path, start, SCAN_BATCH_SIZE)
                except TimeoutError:
                    raise
                except Exception as exc:
                    warnings.append(f"{folder.path}: {exc}")
                    break
                start += SCAN_BATCH_SIZE
                for mail in batch:
                    mail.folder_path = folder.path  # as listed, so that paths can be compared
                mails.extend(batch)
            job.processed += 1
        pairs = find_duplicates(mails, {f.path for f in folders if f.protected})
        job.headers = [extra for extra, _ in pairs]
        job.keepers = {extra.entry_id: kept for extra, kept in pairs}
        by_folder: dict[str, dict[str, Any]] = {}
        for extra, _ in pairs:
            row = by_folder.setdefault(extra.folder_path, {"path": extra.folder_path, "count": 0, "size_bytes": 0})
            row["count"] += 1
            row["size_bytes"] += extra.size_bytes
        job.result = {
            "store": store.name,
            "file_path": store.file_path,
            "checked": len(mails),
            "without_id": sum(not (m.message_id and m.sent_at) for m in mails),
            "count": len(pairs),
            "folders": sorted(by_folder.values(), key=lambda r: (-r["count"], r["path"].casefold())),
            "examples": [
                {
                    "subject": extra.subject,
                    "sender": extra.sender_email,
                    "sent_at": extra.sent_at,
                    "folder": extra.folder_path,
                    "kept_in": kept.folder_path,
                }
                for extra, kept in pairs[:SHOWN_DUPLICATES]
            ],
            "warnings": _short_errors(warnings),
        }

    def start_move_duplicates(self, scan_job_id: str, folders: list[str]) -> str:
        scan = self._ws.year_split.get_job(scan_job_id)
        if scan.kind != "duplicates" or scan.status != "done" or scan.result is None:
            raise ValueError("The search has not finished. Wait for it, or search again.")
        conn = self._ws.get_connector()
        if conn is not scan.connector:
            raise ValueError("The app switched to another mailbox after this search. Search again.")
        store, address = self._store(scan.result["file_path"] or scan.result["store"])
        reason = view_only_reason(store)
        if reason:
            raise ValueError(reason)
        wanted = set(folders)
        extras = [m for m in scan.headers if m.folder_path in wanted and m.entry_id not in scan.moved_ids]
        if not extras:
            raise ValueError("No extra copies are left to move in these folders. Search again.")
        job = YearSplitJob(
            job_id=uuid.uuid4().hex, kind="dedupe", connector=conn, store=address, total=len(extras)
        )
        return self._ws.year_split._start(job, lambda j: self._move_duplicates(j, scan, extras, store.name))

    def _move_duplicates(
        self, job: YearSplitJob, scan: YearSplitJob, extras: list[MailHeader], store_name: str
    ) -> None:
        current = {f.path: f for f in self._list_folders(job)}
        failures_in_a_row = 0
        checked = ""  # the kept copy that was looked up last; its extra copies follow each other

        def _check(move: "MoveJob") -> None:
            nonlocal checked
            source = current.get(move.mail.folder_path)
            if source is None or source.protected:
                raise ValueError(source.protected if source else "The folder no longer exists. Search again.")
            kept = scan.keepers[move.mail.entry_id]
            if kept.entry_id == checked:
                return
            folder = current.get(kept.folder_path)
            if folder is None or not job.connector.mail_is_in_folder(kept.entry_id, kept.store_id, folder):
                raise ValueError(f"The copy to keep is no longer in '{kept.folder_path}', so this one stays.")
            checked = kept.entry_id

        def _progress(move: "MoveJob", moved: bool) -> None:
            nonlocal failures_in_a_row
            job.processed += 1
            failures_in_a_row = 0 if moved else failures_in_a_row + 1
            if moved:
                scan.moved_ids.add(move.mail.entry_id)

        summary = self._ws._run_moves(
            [self._duplicate_move(m, job.store) for m in extras],
            run_prefix="dup",
            source_folder=f"Duplicate mail: {store_name}",
            total_scanned=len(extras),
            root_subfolder="",
            store_label=store_name,
            on_progress=_progress,
            should_stop=lambda: job.cancel.is_set() or failures_in_a_row >= MAX_CONSECUTIVE_FAILURES,
            check=_check,
        )
        self._ws.forget_folder_lists()
        errors = list(summary.errors)
        if failures_in_a_row >= MAX_CONSECUTIVE_FAILURES:
            errors.insert(0, f"Stopped after {failures_in_a_row} failures in a row.")
        job.result = {
            "run_id": summary.run_id,
            "moved": summary.total_moved,
            "remaining": len(extras) - summary.total_moved,
            "folder": DUPLICATES_FOLDER,
            "errors": _short_errors(errors),
        }

    @staticmethod
    def _duplicate_move(mail: MailHeader, store_address_: str) -> "MoveJob":
        from .workspace import MoveJob

        path = f"{DUPLICATES_FOLDER}/{mail.folder_path}"
        return MoveJob(
            mail=mail.to_mail(),
            target_folder_path=path,
            actions=ActionConfig(),
            matched_folder=path,
            rule_label="Duplicate",
            summary=f"Move extra copy to {DUPLICATES_FOLDER}",
            target_store=store_address_,
        )

    # --- Empty data files --------------------------------------------------

    def _file_kept_because(self, store: StoreHealthInfo) -> str:
        """Why the app needs this PST, whatever it holds."""
        if store.is_active:
            return "New mail is filed into this PST."
        if store.is_default:
            return "It is the default data file of Outlook."
        if store.status == "error":
            return "Outlook cannot open it, so it may hold mail that is not visible."
        if not store.file_path.lower().endswith(".pst"):
            return "Its file is not known."
        names = {store.name.strip().casefold(), store.file_path.strip().casefold()}
        if any(sf.store.strip().casefold() in names for sf in self._ws.storage_config.source_folders):
            return "It is open in the list of source emails. Choose another source first."
        return ""

    def start_find_empty_files(self) -> str:
        conn = self._ws.get_connector()
        stores = [s for s in self._ws.year_split._stores(conn) if s.store_type == "pst"]
        if not stores:
            raise ValueError("No PST file is open in Outlook.")
        job = YearSplitJob(job_id=uuid.uuid4().hex, kind="emptyfiles", connector=conn, total=len(stores))
        return self._ws.year_split._start(job, lambda j: self._find_empty_files(j, stores))

    def _find_empty_files(self, job: YearSplitJob, stores: list[StoreHealthInfo]) -> None:
        files: list[dict[str, Any]] = []
        for store in stores:
            if job.cancel.is_set():
                return
            reason = self._file_kept_because(store)
            if not reason:
                try:
                    reason = job.connector.find_store_use(store_address(store, stores), job.cancel.is_set)
                except TimeoutError:
                    raise
                except Exception as exc:
                    reason = f"It could not be checked: {exc}"
            files.append(
                {
                    "name": store.name,
                    "path": store.file_path,
                    "size_bytes": store.size_bytes,
                    "empty": not reason,
                    "note": reason,
                }
            )
            job.processed += 1
        job.result = {"files": files}

    def start_remove_files(self, scan_job_id: str, paths: list[str]) -> str:
        scan = self._ws.year_split.get_job(scan_job_id)
        if scan.kind != "emptyfiles" or scan.status != "done" or scan.result is None:
            raise ValueError("The check has not finished. Wait for it, or check again.")
        conn = self._ws.get_connector()
        if conn is not scan.connector:
            raise ValueError("The app switched to another mailbox after this check. Check again.")
        allowed = {f["path"] for f in scan.result["files"] if f["empty"]}
        if not paths or set(paths) - allowed:
            raise ValueError("Choose files that were empty in this check.")
        wanted = list(dict.fromkeys(paths))
        job = YearSplitJob(job_id=uuid.uuid4().hex, kind="removefiles", connector=conn, total=len(wanted))
        return self._ws.year_split._start(job, lambda j: self._remove_files(j, wanted))

    def _remove_files(self, job: YearSplitJob, paths: list[str]) -> None:
        result: dict[str, Any] = {"removed": [], "left": [], "errors": []}
        job.result = result
        with self._ws.outlook_first():
            try:
                for path in paths:
                    if job.cancel.is_set():
                        break
                    job.processed += 1
                    try:
                        stores = self._ws.year_split._stores(job.connector)
                        store = next((s for s in stores if s.file_path.casefold() == path.casefold()), None)
                        if store is None:
                            raise ValueError("It is no longer open in Outlook, so it was left alone.")
                        if reason := self._file_kept_because(store):
                            raise ValueError(reason)
                        job.connector.detach_empty_store(store_address(store, stores))
                    except OperationPendingError as exc:
                        result["errors"].append(f"{path}: {exc} Stopped here.")
                        break
                    except Exception as exc:
                        result["errors"].append(f"{path}: {exc}")
                        continue
                    self._recycle(job, path, result)
                    self._forget_archive(path)
            finally:
                self._ws.forget_folder_lists()
                self._ws.invalidate_inbox_cache()

    @staticmethod
    def _recycle(job: YearSplitJob, path: str, result: dict[str, Any]) -> None:
        reason = ""
        for attempt in range(RECYCLE_TRIES):
            if attempt:
                time.sleep(RECYCLE_WAIT_S)
            try:
                job.connector.recycle_store_file(path)
                result["removed"].append(path)
                return
            except OSError as exc:
                reason = str(exc)
        result["left"].append({"path": path, "reason": reason})

    def _forget_archive(self, path: str) -> None:
        with self._ws.lock:
            cfg = self._ws.storage_config
            kept = [a for a in cfg.archive_stores if a.path.strip().casefold() != path.casefold()]
            if len(kept) != len(cfg.archive_stores):
                cfg.archive_stores = kept
                self._ws.save_storage(cfg)

    def retry_recycle(self, job_id: str) -> dict[str, Any]:
        """Try the files again that Outlook still had locked after closing them."""
        job = self._ws.year_split.get_job(job_id)
        if job.kind != "removefiles" or job.status == "running" or job.result is None:
            raise ValueError("There is nothing to try again.")
        if self._ws.get_connector() is not job.connector:
            raise ValueError("The app switched to another mailbox.")
        with self._ws._exclusive_run():
            waiting, job.result["left"] = job.result["left"], []
            open_files = {os.path.normcase(s.file_path) for s in job.connector.list_stores() if s.file_path}
            for item in waiting:
                path = item["path"]
                if os.path.normcase(path) in open_files:
                    job.result["errors"].append(f"{path}: it was opened in Outlook again, so it was left alone.")
                else:
                    self._recycle(job, path, job.result)
        return job.result

    def restore(self, job_id: str) -> int:
        """Create the removed folders again (they were empty)."""
        job = self._ws.year_split.get_job(job_id)
        if job.kind != "cleanup" or job.status == "running" or job.result is None:
            raise ValueError("There is nothing to create again.")
        if self._ws.get_connector() is not job.connector:
            raise ValueError("The app switched to another mailbox.")
        paths = list(job.result["removed"])
        with self._ws._exclusive_run(), self._ws.outlook_first():
            job.connector.ensure_folder_paths(job.store, paths)
            job.result["removed"] = []
        self._ws.forget_folder_lists()
        return len(paths)
