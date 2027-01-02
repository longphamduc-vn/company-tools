"""Abstract MailConnector interface shared by Outlook Classic COM and offline Sandbox."""

from __future__ import annotations

from abc import ABC, abstractmethod
from concurrent.futures import Future
from pathlib import Path
from typing import Any, Callable, Optional

from ..core.models import (
    ActionConfig,
    FolderStat,
    MailDetail,
    MailHeader,
    MailMessage,
    StoreHealthInfo,
)


class OperationPendingError(TimeoutError):
    """The mail client did not answer in time, but the operation is running and may still complete."""

    def __init__(self, future: "Future[Any]") -> None:
        super().__init__("Outlook did not respond in time; the operation may still complete in the background.")
        self.future = future


# Source path that means "every mail folder of the store"
ALL_FOLDERS = "*"
# Ending of a source path that means "this folder and everything below it"
SUBFOLDERS_SUFFIX = "/*"


class MailConnector(ABC):
    name: str = "base"

    @abstractmethod
    def get_status(self) -> dict[str, Any]:
        """Return live connector connection status and capabilities."""

    @abstractmethod
    def list_stores(self) -> list[StoreHealthInfo]:
        """List all mounted mail accounts and local PST stores."""

    @abstractmethod
    def list_source_folders(self) -> list[dict[str, str]]:
        """List candidate source inbox/folders for scanning."""

    @abstractmethod
    def fetch_mails(
        self,
        source_store: str = "",
        source_path: str = "Inbox",
        limit: int = 150,
        fallback_to_default_inbox: bool = True,
    ) -> list[MailMessage]:
        """Fetch recent emails from the specified source store/folder."""

    @abstractmethod
    def get_mail_detail(self, entry_id: str, store_id: str = "") -> MailDetail:
        """Fetch full body (plain + HTML), recipients, and attachments for one email."""

    @abstractmethod
    def open_mail_in_client(self, entry_id: str, store_id: str = "") -> bool:
        """Open the email natively inside the desktop mail client (e.g. Outlook MailItem.Display())."""

    @abstractmethod
    def grab_selected_mails(self) -> list[MailMessage]:
        """Return emails currently selected by the user in the desktop mail client."""

    @abstractmethod
    def list_store_folder_tree(self, store_name: str, max_depth: int = 6) -> list[str]:
        """Return all relative folder paths inside a given store (for Rescue/Import)."""

    @abstractmethod
    def create_and_mount_store(self, display_name: str, file_path: str) -> StoreHealthInfo:
        """Create a new Unicode PST data file and mount it into the client."""

    @abstractmethod
    def ensure_folder_path(self, store_name: str, folder_path: str, root_subfolder: str = "") -> str:
        """Ensure nested folder path exists inside target store; returns normalized path."""

    def ensure_folder_paths(self, store_name: str, folder_paths: list[str], root_subfolder: str = "") -> list[str]:
        """Create all missing folders; returns their full paths."""
        return [self.ensure_folder_path(store_name, path, root_subfolder=root_subfolder) for path in folder_paths]

    # Progress of a running apply or rule run, and the request to stop the run after the current rule
    rules_progress: Optional[dict[str, Any]] = None
    rules_stop: bool = False

    @abstractmethod
    def move_mail(
        self,
        mail: MailMessage,
        target_store_name: str,
        target_folder_path: str,
        actions: ActionConfig,
        root_subfolder: str = "",
    ) -> tuple[str, str, str]:
        """Apply actions and move/copy mail to target store/folder.

        Returns (new_entry_id, new_store_id, resolved_target_path).
        """

    @abstractmethod
    def undo_move(
        self,
        new_entry_id: str,
        new_store_id: str,
        old_store_id: str,
        old_folder_path: str,
    ) -> bool:
        """Move a previously moved email back to its original store & folder."""

    @abstractmethod
    def delete_copied_mail(self, entry_id: str, store_id: str) -> bool:
        """Delete a copy created by this app (used to undo "Copy only" rules)."""

    def load_mail_details(self, mails: list[MailMessage]) -> dict[str, MailMessage]:
        """Return fully-read mails (body, recipients, attachments, headers) keyed by the given entry_id."""
        return {}

    def pop_move_warning(self) -> str:
        """Return and clear the non-fatal problem of the last `move_mail` (mail moved, extra action failed)."""
        return ""

    # --- Split mail by sent year -------------------------------------------

    def list_mail_folders(self, store_name: str) -> list[str]:
        """Mail folder paths relative to the store root, without Drafts, Outbox, Deleted, Junk and search folders."""
        raise NotImplementedError

    def read_mail_folders(
        self, store_name: str, folder_paths: list[str], limit: int
    ) -> tuple[list[MailMessage], list[str]]:
        """Newest `limit` mails of each folder, plus one message for each folder that could not be read."""
        mails: list[MailMessage] = []
        errors: list[str] = []
        for path in folder_paths:
            try:
                mails.extend(self.fetch_mails(store_name, path, limit, fallback_to_default_inbox=False))
            except Exception as exc:
                errors.append(f"{path}: {exc}")
        return mails, errors

    def iter_folder_headers(
        self, store_name: str, folder_path: str, start: int, count: int
    ) -> tuple[list[MailHeader], bool]:
        """Read rows `start`..`start + count` of one folder; the bool says whether more rows remain.

        Non-mail and unsent items are left out, so a batch may hold fewer than `count` headers.
        """
        raise NotImplementedError

    def restore_moved_mail(
        self, new_entry_id: str, new_store_id: str, old_store_id: str, old_folder_path: str
    ) -> None:
        """Move a mail back to its exact original store and folder, or raise with the reason."""
        if not self.undo_move(new_entry_id, new_store_id, old_store_id, old_folder_path):
            raise ValueError("the mail or its original store was not found")

    def attach_existing_store(self, file_path: str, fallback_name: str = "") -> StoreHealthInfo:
        """Open an existing PST under its own name. `fallback_name` is for connectors that cannot read it."""
        return self.create_and_mount_store(fallback_name or Path(file_path).stem, file_path)

    def rename_store(self, file_path: str, display_name: str) -> str:
        """Change the name Outlook shows for an open PST; returns the name it has afterwards."""
        raise NotImplementedError

    # --- Folder sizes and empty folders --------------------------------------

    def list_all_folders(self, store_name: str) -> list[FolderStat]:
        """Every folder of the store, parents first, not measured yet. Search folders are left out."""
        raise NotImplementedError

    def measure_folder(self, store_name: str, folder: FolderStat, should_stop: Callable[[], bool]) -> None:
        """Fill in the number, size and dates of all items directly in the folder, of any type."""
        raise NotImplementedError

    def remove_empty_folder(self, store_name: str, folder: FolderStat) -> None:
        """Delete the folder, or raise when it holds anything or is not the folder that was listed."""
        raise NotImplementedError

    def mail_is_in_folder(self, entry_id: str, store_id: str, folder: FolderStat) -> bool:
        """Whether this mail still exists and is directly in `folder`."""
        raise NotImplementedError

    # --- Empty data files ----------------------------------------------------

    def find_store_use(self, store_name: str, should_stop: Callable[[], bool]) -> str:
        """Why a data file is needed: what it holds, or that mail is delivered to it. "" when it is empty."""
        raise NotImplementedError

    def detach_empty_store(self, store_name: str) -> None:
        """Close the data file in Outlook; raises when it is not empty at that moment. The file itself stays."""
        raise NotImplementedError

    def recycle_store_file(self, file_path: str) -> None:
        """Move a closed data file to the Recycle Bin, or raise with the reason."""
        raise NotImplementedError

    # --- Managed Outlook rules ---------------------------------------------

    def read_managed_rules(self) -> list[dict[str, Any]]:
        """Rules named `[MRS:...]` with normalised conditions, actions, enabled flag and order."""
        raise NotImplementedError

    def apply_managed_rules(
        self, compiled: list[dict[str, Any]], target_store_name: str, root_subfolder: str
    ) -> dict[str, Any]:
        """Replace the managed rules with `compiled`; rules made by the user are never touched."""
        raise NotImplementedError

    def run_managed_rules(self, rule_names: list[str], store_name: str, folder_path: str) -> dict[str, Any]:
        """Let Outlook run the named managed rules on existing mail."""
        raise NotImplementedError

    def backup_managed_rules(self) -> list[dict[str, Any]]:
        """Serialisable copy of the managed rules, taken before they are changed."""
        raise NotImplementedError

    def ingest_mail_file(self, filename: str, raw_bytes: bytes) -> MailMessage:
        from .mail_parser import parse_mail_file

        return parse_mail_file(filename, raw_bytes)

    def close(self) -> None:
        return None
