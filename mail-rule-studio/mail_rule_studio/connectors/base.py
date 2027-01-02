"""Abstract MailConnector interface shared by Outlook Classic COM and offline Sandbox."""

from __future__ import annotations

from abc import ABC, abstractmethod
from concurrent.futures import Future
from typing import Any

from ..core.models import (
    ActionConfig,
    MailDetail,
    MailMessage,
    RescuedOutlookRule,
    RulesDocument,
    StoreHealthInfo,
)


class OperationPendingError(TimeoutError):
    """The mail client did not answer in time, but the operation is running and may still complete."""

    def __init__(self, future: "Future[Any]") -> None:
        super().__init__("Outlook did not respond in time; the operation may still complete in the background.")
        self.future = future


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
    def inspect_existing_native_rules(self) -> tuple[bool, str, list[RescuedOutlookRule]]:
        """Inspect native rules (including broken rules pointing to old/missing PSTs).

        Returns (supported, message, rescued_rules).
        """

    @abstractmethod
    def sync_native_rules(
        self,
        doc: RulesDocument,
        target_store_name: str,
        root_subfolder: str = "",
        dry_run: bool = False,
        me_email: str = "",
    ) -> dict[str, Any]:
        """Create/rebuild compatible [MRS:...] native rules pointing to `target_store_name`."""

    @abstractmethod
    def delete_copied_mail(self, entry_id: str, store_id: str) -> bool:
        """Delete a copy created by this app (used to undo "Copy only" rules)."""

    def load_mail_details(self, mails: list[MailMessage]) -> dict[str, MailMessage]:
        """Return fully-read mails (body, recipients, attachments, headers) keyed by the given entry_id."""
        return {}

    def pop_move_warning(self) -> str:
        """Return and clear the non-fatal problem of the last `move_mail` (mail moved, extra action failed)."""
        return ""

    def ingest_mail_file(self, filename: str, raw_bytes: bytes) -> MailMessage:
        from .mail_parser import parse_mail_file

        return parse_mail_file(filename, raw_bytes)

    def close(self) -> None:
        return None
