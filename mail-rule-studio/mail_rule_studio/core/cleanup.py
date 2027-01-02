"""Folder sizes of a store, and removal of empty folders in archive PST files.

Only on explicit request. Mail is never deleted: a folder is removed only when it is empty at that very moment.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from ..connectors.base import OperationPendingError
from .models import FolderStat, StoreHealthInfo
from .year_split import YearSplitJob, store_address
from .yaml_store import iter_tree, normalize_folder_path

if TYPE_CHECKING:
    from .workspace import WorkspaceManager

MAX_REPORTED_ERRORS = 50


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
                folder.protected = "This folder is in your rule tree."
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
                hidden = len(errors) - MAX_REPORTED_ERRORS
                if hidden > 0:
                    errors = [*errors[:MAX_REPORTED_ERRORS], f"... and {hidden} more."]
                job.result = {"removed": removed, "errors": errors}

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
