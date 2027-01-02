"""Central workspace state manager coordinating YAML docs, Storage Policy, Audit Log, and Connectors."""

from __future__ import annotations

import functools
import os
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from ..connectors.base import MailConnector, OperationPendingError
from ..connectors.outlook_com import OutlookCOMConnector
from ..connectors.sandbox import SandboxConnector
from .audit_log import AuditLogStore
from .conflict_detector import analyze_native_compatibility, compile_native_rules_plan, detect_conflicts
from .inference import suggest_rules_for_mails
from .source_reader import DetailsLoader, FolderReader, SingleFolderReader, is_multi_folder
from .models import (
    ActionConfig,
    BranchOverride,
    ExecutionMoveRecord,
    ExecutionRunSummary,
    ImportDiffReport,
    MailAttachmentInfo,
    MailDetail,
    MailMessage,
    RuleEntry,
    RulesDocument,
    SourceFolderConfig,
    StorageLocalConfig,
    StoreHealthInfo,
    StorePolicy,
    StoreRef,
    SuggestedRuleOption,
    TeamSource,
    TreeNode,
)
from .rule_engine import mail_needs_details, run_dry_run
from .store_manager import (
    DEFAULT_PST_NAMES,
    default_pst_base_dir,
    detect_year_rollover_needed,
    evaluate_store_health,
    find_year_store_file,
    record_rotation_in_config,
    scan_disk_pst_files,
    suggest_next_store,
)
from .year_split import YearSplitManager
from .yaml_store import (
    add_folder,
    apply_import_yaml,
    atomic_write_text,
    build_effective_document,
    canonical_rule_key,
    delete_folder,
    dump_rules_yaml,
    ensure_tree_path,
    export_branch_yaml,
    find_node,
    iter_tree,
    load_rules_document,
    load_storage_config,
    move_folder,
    move_rule_between_folders,
    normalize_folder_path,
    parse_rule_entry,
    parse_rules_yaml,
    preview_import_yaml,
    rename_folder,
    save_rules_document,
    save_storage_config,
)


STARTER_RULES_YAML = """schema_version: 1
metadata:
  name: "Team 1 Mail Rules"
  description: "Tree-as-Rule email classification by Team / Part"
  author: "team-lead"
  version: "1.0.0"

variables:
  vendor_domains:
    - "@siemens.com"
    - "@rockwell.com"
  scada_senders:
    - "alert@scada.local"
    - "report@mes.local"

tree:
  00_VIP:
    _priority: 5
    _rule:
      - label: "Engineering Manager"
        from: "manager@company.com"
    _actions:
      flag: true
      stop_processing: true

  team 1:
    part 1:
      _rule:
        - nguoi_1@company.com
        - nguoi_2@company.com
        - label: "Part 1 Vendor Quotes"
          all:
            - from_domain: "$vendor_domains"
            - subject: "[Part 1]"
          except:
            - subject: "[Draft]"
          attachment_ext: [".pdf", ".xlsx"]
    part 2:
      _rule:
        - nguoi_3@company.com
      nguoi_4:
        _inherit_parent: false
        _rule:
          - nguoi_4@company.com

  99_Alerts:
    SCADA:
      _rule:
        - label: "SCADA/MES Alerts"
          all:
            - from: "$scada_senders"
            - regex: "\\\\[(WARN|ALARM|FAULT)\\\\]"
      _actions:
        category: "Red Category"
        stop_processing: true
"""


EMPTY_REAL_RULES_YAML = """schema_version: 1
metadata:
  name: "My Mail Rules"
  description: "Tree-as-Rule Outlook configuration"
  version: "1.0.0"

tree: {}
"""

DEMO_ME_EMAIL = "nguyenvana@company.com"
DETAILS_CACHE_MAX = 3000
SEEN_SOURCES_MAX = 5
# The name Outlook gives every new PST
RUN_BUSY_MESSAGE = "Another job is scanning or moving mail. Wait for it to finish, or cancel it."


class MissingStoreFileError(ValueError):
    """The active PST file is gone. Only the user may decide to create a new one."""


class RunBusyError(ValueError):
    """Another job already holds the run lock."""

    def __init__(self) -> None:
        super().__init__(RUN_BUSY_MESSAGE)


@dataclass
class MoveJob:
    mail: MailMessage
    target_folder_path: str
    actions: ActionConfig
    matched_folder: str
    rule_label: str
    summary: str
    # "" = the store active when the run starts
    target_store: str = ""


def _locked(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Serialize read-modify-write cycles on the YAML files (FastAPI runs requests in parallel threads)."""

    @functools.wraps(fn)
    def wrapper(self: "WorkspaceManager", *args: Any, **kwargs: Any) -> Any:
        with self.lock:
            return fn(self, *args, **kwargs)

    return wrapper


class WorkspaceManager:
    """Owns persistent YAML files, SQLite audit DB, and the active MailConnector.

    Cleanly isolates Real Outlook Classic data (`data_dir`) from Demo/Sandbox data (`sandbox_data_dir`)
    so sample/demo rules never pollute a real machine.
    """

    def __init__(
        self,
        data_dir: Path,
        samples_dir: Optional[Path] = None,
        mode: str = "real",
        sandbox_data_dir: Optional[Path] = None,
    ) -> None:
        self.real_data_dir = Path(data_dir)
        self.sandbox_data_dir = (
            Path(sandbox_data_dir)
            if sandbox_data_dir
            else (self.real_data_dir.parent / f"{self.real_data_dir.name}_sandbox")
        )
        self.samples_dir = Path(samples_dir) if samples_dir else None

        self.lock = threading.RLock()
        self._run_lock = threading.Lock()
        self._details_cache: dict[str, MailMessage] = {}
        self._sandbox = SandboxConnector()
        self._outlook: Optional[OutlookCOMConnector] = None
        self._dropped_mail_cache: dict[str, MailMessage] = {}
        self._inbox_cache: Optional[tuple[float, str, str, int, list[MailMessage]]] = None
        self._inbox_cache_ttl_s: float = 15.0
        # What the last full refresh read from Outlook, reused after edits that only touch the YAML
        self._outlook_snapshot: Optional[dict[str, Any]] = None
        self._outlook_generation = 0
        self._reader_lock = threading.Lock()
        # Cleared while folders are created or mail is moved, so background reading does not slow that down
        self._may_read = threading.Event()
        self._may_read.set()
        self._outlook_jobs = 0
        self._outlook_jobs_lock = threading.Lock()
        self.rules_running = False
        self._reader: Optional[FolderReader] = None
        self._named_psts: set[str] = set()  # files whose name in Outlook was already set or refused
        self._loading = 0  # full loads that are waiting for Outlook right now
        # Mails last read per source, listed while the source is read again so that the list never goes blank
        self._seen_mails: dict[tuple[Any, ...], list[MailMessage]] = {}
        # Kept when the snapshot is dropped, for the time Outlook is too busy to answer
        self._last_snapshot: Optional[dict[str, Any]] = None
        self._folder_lists: dict[str, list[str]] = {}
        self._folder_list_locks: dict[str, threading.Lock] = {}
        self._details_loader = DetailsLoader(self._load_details, self._may_read)
        # (path, error) of the last automatic PST creation, so a blocked folder is not retried on every refresh
        self._auto_create_failure: Optional[tuple[str, str]] = None

        self.year_split = YearSplitManager(self)

        self._active_mode: str = "demo" if mode == "demo" else "real"
        self._bind_profile_dir()

    def invalidate_inbox_cache(self) -> None:
        self._inbox_cache = None
        self._outlook_snapshot = None
        self._outlook_generation += 1
        self._stop_reader()

    def forget_folder_lists(self) -> None:
        self._folder_lists.clear()

    @contextmanager
    def outlook_first(self) -> Iterator[None]:
        """Pause background reading while Outlook creates folders, moves mail or runs rules."""
        with self._outlook_jobs_lock:
            self._outlook_jobs += 1
            self._may_read.clear()
        try:
            yield
        finally:
            with self._outlook_jobs_lock:
                self._outlook_jobs -= 1
                if not self._outlook_jobs:
                    self._may_read.set()

    def _stop_reader(self) -> None:
        with self._reader_lock:
            if self._reader is not None:
                self._remember_mails(self._reader)
                self._reader.cancel()
                self._reader = None

    def _remember_mails(self, reader: FolderReader) -> None:
        if reader.finished.is_set() and reader.failure is None and not reader.cancelled and not reader.progress()["error"]:
            key = (str(self.data_dir), *reader.key)
            self._seen_mails.pop(key, None)
            self._seen_mails[key] = reader.mails()
            while len(self._seen_mails) > SEEN_SOURCES_MAX:
                self._seen_mails.pop(next(iter(self._seen_mails)))

    def _replaced_reader_mails(self, store: str, path: str, limit: int) -> list[MailMessage]:
        """Ends the current reader; returns what to list until the new one has read this source."""
        reader, key = self._reader, (store.casefold(), path.casefold(), limit)
        if reader is not None:
            self._remember_mails(reader)
            reader.cancel()
            if reader.key == key:
                return reader.mails()
        return self._seen_mails.get((str(self.data_dir), *key), [])

    def _bind_profile_dir(self) -> None:
        self.data_dir = self.sandbox_data_dir if self._active_mode == "demo" else self.real_data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.personal_rules_path = self.data_dir / "personal-rules.yaml"
        self.storage_config_path = self.data_dir / "storage.local.yaml"
        self.audit = AuditLogStore(self.data_dir / "audit.db")
        self._ensure_initialized()

    def _ensure_initialized(self) -> None:
        is_demo = self._active_mode == "demo"
        if not self.personal_rules_path.exists():
            atomic_write_text(self.personal_rules_path, STARTER_RULES_YAML if is_demo else EMPTY_REAL_RULES_YAML)

        if not self.storage_config_path.exists():
            default_store_dir = default_pst_base_dir()
            year = datetime.now().year
            if is_demo:
                cfg = StorageLocalConfig(
                    connector="sandbox",
                    me="nguyenvana@company.com",
                    source_folders=[SourceFolderConfig(store="nguyenvana@company.com (IMAP)", path="Inbox")],
                    store_policy=StorePolicy(
                        base_dir=default_store_dir,
                        naming_pattern="Mail_{year}_{seq:02d}.pst",
                        display_pattern="Mail_{year}_{seq:02d}",
                        rotate_yearly=True,
                        max_size_gb=15.0,
                        warn_ratio=0.85,
                        active_store=StoreRef(
                            name=f"Mail_{year}_01",
                            path=str(Path(default_store_dir) / f"Mail_{year}_01.pst"),
                            status="active",
                        ),
                    ),
                    archive_stores=[
                        StoreRef(name="Mail_2025_01", path=r"D:\MailArchive\Mail_2025_01.pst", status="archived"),
                        StoreRef(name="Mail_2026_01", path=r"D:\MailArchive\Mail_2026_01.pst", status="archived"),
                    ],
                )
            else:
                # Real / Release mode starts completely clean — auto-discovers live Outlook stores on connect!
                cfg = StorageLocalConfig(
                    connector="outlook_com",
                    me="",
                    source_folders=[],
                    store_policy=StorePolicy(
                        base_dir=default_store_dir,
                        naming_pattern="Mail_{year}_{seq:02d}.pst",
                        display_pattern="Mail_{year}_{seq:02d}",
                        rotate_yearly=True,
                        max_size_gb=15.0,
                        warn_ratio=0.85,
                        active_store=None,
                    ),
                    archive_stores=[],
                )
            save_storage_config(self.storage_config_path, cfg)

    @_locked
    def _auto_discover_real_outlook_defaults(
        self,
        status: Optional[dict[str, Any]] = None,
        live_stores: Optional[list[Any]] = None,
        live_sources: Optional[list[dict[str, str]]] = None,
    ) -> None:
        """Populate empty OR stale/missing source_folders, `me`, and active_store from real Outlook Classic."""
        cfg = self.storage_config
        if cfg.connector != "outlook_com":
            return
        conn = self.get_connector("outlook_com")
        st = status if status is not None else conn.get_status()
        if not st.get("connected"):
            return

        # Settings left over from the sandbox demo may be replaced; the user's own choices may not
        demo_leftover = cfg.me.strip().lower() == DEMO_ME_EMAIL or any(
            sf.store.lower().startswith(DEMO_ME_EMAIL) for sf in cfg.source_folders
        )
        changed = False
        if (not cfg.me or cfg.me.strip().lower() == DEMO_ME_EMAIL) and st.get("primary_smtp"):
            cfg.me = str(st["primary_smtp"])
            changed = True

        try:
            stores = live_stores if live_stores is not None else conn.list_stores()
            valid_store_names = {s.name.strip().lower() for s in stores}
            valid_store_paths = {s.file_path.strip().lower() for s in stores if s.file_path}

            # Heal empty OR stale source_folders (e.g. old sandbox 'nguyenvana@company.com (IMAP)')
            src_missing = (
                not cfg.source_folders
                or (
                    cfg.source_folders[0].store
                    and cfg.source_folders[0].store.strip().lower() not in valid_store_names | valid_store_paths
                )
            )
            if src_missing:
                sources = live_sources if live_sources is not None else conn.list_source_folders()
                if sources:
                    # sources[0] is guaranteed to be Default Store (✓)
                    cfg.source_folders = [SourceFolderConfig(store=sources[0]["store"], path=sources[0]["path"])]
                    changed = True

            # Fill an empty active_store, or one left over from the sandbox
            active_ref = cfg.store_policy.active_store
            by_path = next(
                (
                    s
                    for s in stores
                    if active_ref
                    and active_ref.path
                    and s.file_path.strip().lower() == active_ref.path.strip().lower()
                ),
                None,
            )
            if active_ref and by_path and active_ref.name.strip().lower() not in valid_store_names:
                # Same file, renamed in Outlook
                active_ref.name = by_path.name
                changed = True
            active_valid = bool(
                active_ref
                and (
                    active_ref.name.strip().lower() in valid_store_names
                    or (active_ref.path and active_ref.path.strip().lower() in valid_store_paths)
                )
            )
            # A chosen PST that is merely unmounted must never be swapped for another store
            keep_unmounted = bool(active_ref and active_ref.path.lower().endswith(".pst") and not demo_leftover)
            if not active_valid and not keep_unmounted:
                pst_stores = [s for s in stores if s.store_type == "pst" and s.status != "error"]
                if pst_stores:
                    pick = sorted(pst_stores, key=lambda s: s.name.lower())[-1]
                    cfg.store_policy.active_store = StoreRef(name=pick.name, path=pick.file_path, status="active")
                    changed = True
                elif active_ref is not None:
                    # Nothing valid is left. A mailbox is never picked as the target without asking
                    cfg.store_policy.active_store = None
                    changed = True
        except Exception:
            pass
        if changed:
            self.save_storage(cfg)
            self.invalidate_inbox_cache()

    @_locked
    def clear_workspace_tree(self) -> RulesDocument:
        """Reset current profile's personal-rules.yaml to a clean empty tree."""
        blank = parse_rules_yaml(EMPTY_REAL_RULES_YAML, source_layer="personal")
        self.save_personal_doc(blank)
        return blank

    @property
    def storage_config(self) -> StorageLocalConfig:
        return load_storage_config(self.storage_config_path)

    def save_storage(self, cfg: StorageLocalConfig) -> StorageLocalConfig:
        save_storage_config(self.storage_config_path, cfg)
        return cfg

    @property
    def personal_doc(self) -> RulesDocument:
        return load_rules_document(self.personal_rules_path, source_layer="personal")

    def save_personal_doc(self, doc: RulesDocument) -> RulesDocument:
        save_rules_document(self.personal_rules_path, doc, include_team_sources=True)
        return doc

    def effective_doc(self) -> tuple[RulesDocument, list[str]]:
        return build_effective_document(self.personal_doc, base_dir=self.data_dir)

    def get_connector(self, name: Optional[str] = None) -> MailConnector:
        target = name or ("sandbox" if self._active_mode == "demo" else "outlook_com")
        if target == "outlook_com":
            if self._outlook is None:
                self._outlook = OutlookCOMConnector()
            return self._outlook
        return self._sandbox

    @_locked
    def switch_connector(self, name: str) -> dict[str, Any]:
        if name not in ("sandbox", "outlook_com"):
            raise ValueError("Connector must be 'sandbox' or 'outlook_com'.")
        self._active_mode = "demo" if name == "sandbox" else "real"
        self.invalidate_inbox_cache()
        self._bind_profile_dir()
        conn = self.get_connector(name)
        status = conn.get_status()
        cfg = self.storage_config
        cfg.connector = name  # type: ignore[assignment]
        self.save_storage(cfg)
        if name == "outlook_com" and status.get("connected"):
            self._auto_discover_real_outlook_defaults(status=status)
        return status

    def active_source_folder(self) -> tuple[str, str]:
        cfg = self.storage_config
        if cfg.source_folders:
            return cfg.source_folders[0].store, cfg.source_folders[0].path
        return "", "Inbox"

    def active_store_name(self) -> str:
        cfg = self.storage_config
        if cfg.store_policy.active_store and cfg.store_policy.active_store.name:
            return cfg.store_policy.active_store.name
        return ""

    def active_root_subfolder(self) -> str:
        cfg = self.storage_config
        return cfg.store_policy.active_store.root_subfolder if cfg.store_policy.active_store else ""

    # -----------------------------------------------------------------------
    # Snapshot & Mail Fetching
    # -----------------------------------------------------------------------

    def get_enriched_stores(self, raw_stores: Optional[list[Any]] = None) -> dict[str, Any]:
        cfg = self.storage_config
        conn = self.get_connector()
        raw = raw_stores if raw_stores is not None else conn.list_stores()
        stores = evaluate_store_health(raw, cfg)
        next_name, next_path = suggest_next_store(
            cfg.store_policy,
            existing_names=[s.name for s in stores] + [a.name for a in cfg.archive_stores],
            existing_paths=[s.file_path for s in stores] + [a.path for a in cfg.archive_stores],
        )
        year_rollover = detect_year_rollover_needed(cfg)
        disk_psts = scan_disk_pst_files(cfg.store_policy.base_dir, stores)
        return {
            "stores": [s.model_dump() for s in stores],
            "disk_psts": disk_psts,
            "policy": cfg.store_policy.model_dump(),
            "archive_stores": [a.model_dump() for a in cfg.archive_stores],
            "next_suggested": {"name": next_name, "path": next_path},
            "year_rollover_needed": year_rollover,
        }

    def get_mail_detail(self, entry_id: str, store_id: str = "") -> MailDetail:
        if entry_id in self._dropped_mail_cache:
            m = self._dropped_mail_cache[entry_id]
            atts = [MailAttachmentInfo(name=a, size_bytes=0) for a in m.attachments]
            return MailDetail(
                entry_id=m.entry_id,
                store_id=m.store_id,
                store_name=m.store_name,
                folder_path=m.folder_path,
                subject=m.subject,
                sender_name=m.sender_name,
                sender_email=m.sender_email,
                to=list(m.to),
                cc=list(m.cc),
                received_at=m.received_at,
                body_text=m.body_text or m.body_preview,
                body_html="",
                has_attachment=m.has_attachment or bool(atts),
                attachments=atts,
                is_read=m.is_read,
                categories=list(m.categories),
            )
        return self.get_connector().get_mail_detail(entry_id=entry_id, store_id=store_id)

    def open_mail_in_client(self, entry_id: str, store_id: str = "") -> bool:
        return self.get_connector().open_mail_in_client(entry_id=entry_id, store_id=store_id)

    @_locked
    def ensure_active_store_attached(self) -> Optional[dict[str, Any]]:
        """Re-open the existing active .pst in Outlook if auto_attach_pst is enabled and it is not open.

        Never creates a file: raises MissingStoreFileError, so the user can decide to create it.
        """
        cfg = self.storage_config
        active = cfg.store_policy.active_store
        if not cfg.store_policy.auto_attach_pst or active is None:
            return None
        if not active.path or not active.path.lower().endswith(".pst"):
            return None
        conn = self.get_connector()
        if not conn.get_status().get("connected"):
            return None
        mounted = conn.list_stores()
        want_name = active.name.strip().lower()
        want_path = active.path.strip().lower()
        already = any(
            s.name.strip().lower() == want_name
            or (s.file_path and s.file_path.strip().lower() == want_path)
            for s in mounted
        )
        if already:
            return None
        if not Path(active.path).is_file():
            raise MissingStoreFileError(
                f"PST file '{active.path}' does not exist, so '{active.name}' could not be opened. "
                "Reconnect its drive, choose another store, or create the file in Settings."
            )
        info = conn.attach_existing_store(active.path, fallback_name=active.name)
        if info.name != active.name:
            active.name = info.name
            self.save_storage(cfg)
        return info.model_dump()

    @staticmethod
    def _open_or_create_store(conn: MailConnector, name: str, path: str) -> StoreHealthInfo:
        """For explicit user actions only: this one does create a missing file."""
        if Path(path).is_file():
            return conn.attach_existing_store(path, fallback_name=name)
        return conn.create_and_mount_store(name, path)

    def _active_store_is_mounted(self, stores: list[Any]) -> bool:
        active = self.storage_config.store_policy.active_store
        if active is None:
            return False
        name, path = active.name.strip().lower(), active.path.strip().lower()
        return any(s.name.strip().lower() == name or (path and s.file_path.strip().lower() == path) for s in stores)

    def _load_details(self, mails: list[MailMessage]) -> None:
        fetched = self.get_connector().load_mail_details(mails)
        if len(self._details_cache) + len(fetched) > DETAILS_CACHE_MAX:
            self._details_cache.clear()
        self._details_cache.update(fetched)

    def _hydrate_shown(self, doc: RulesDocument, mails: list[MailMessage]) -> list[MailMessage]:
        """Like hydrate_for_rules, but only waits a moment: the rest is loaded in the background."""
        if self._active_mode != "real":
            return self.hydrate_for_rules(doc, mails)
        me = self.storage_config.me
        wanted = [m for m in mails if mail_needs_details(doc, m, me_email=me)]
        self._details_loader.want([m for m in wanted if m.entry_id not in self._details_cache])
        ready = {m.entry_id for m in wanted if m.entry_id in self._details_cache}
        return self._hydrate(mails, lambda m: m.entry_id in ready) if ready else mails

    def _hydrate(self, mails: list[MailMessage], needs: Callable[[MailMessage], bool]) -> list[MailMessage]:
        """Load full content for the mails whose rules depend on it (the fast reader skips it)."""
        wanted = [m for m in mails if needs(m)]
        if not wanted:
            return mails
        cache = self._details_cache
        details = {m.entry_id: full for m in wanted if (full := cache.get(m.entry_id)) is not None}
        missing = [m for m in wanted if m.entry_id not in details]
        if missing:
            try:
                fetched = self.get_connector().load_mail_details(missing)
            except Exception:
                # Undecided mails keep details_loaded=False, so their rules do not fire
                fetched = {}
            if len(self._details_cache) + len(fetched) > DETAILS_CACHE_MAX:
                self._details_cache.clear()
            self._details_cache.update(fetched)
            details.update(fetched)
        out: list[MailMessage] = []
        for m in mails:
            full = details.get(m.entry_id)
            if full is None:
                out.append(m)
                continue
            out.append(
                m.model_copy(
                    update={
                        # The fast reader may only know the internal Exchange name of a colleague
                        "sender_email": full.sender_email
                        if "@" in full.sender_email and "@" not in m.sender_email
                        else m.sender_email,
                        "to": list(full.to),
                        "cc": list(full.cc),
                        "attachments": list(full.attachments),
                        "has_attachment": m.has_attachment or full.has_attachment,
                        "body_preview": full.body_preview,
                        "body_text": full.body_text,
                        "headers": dict(full.headers),
                        "details_loaded": True,
                    }
                )
            )
        return out

    def hydrate_for_rules(self, doc: RulesDocument, mails: list[MailMessage]) -> list[MailMessage]:
        me = self.storage_config.me
        return self._hydrate(mails, lambda m: mail_needs_details(doc, m, me_email=me))

    @_locked
    def attach_pst_store(
        self,
        file_path: str,
        display_name: str = "",
        set_active: bool = True,
        provision_folders: bool = True,
    ) -> dict[str, Any]:
        """Attach a .pst file, creating it if missing. An existing file keeps its own name in Outlook."""
        raw_fp = (file_path or "").strip()
        if not raw_fp:
            raise ValueError("PST file path cannot be empty.")
        cfg = self.storage_config
        p = Path(raw_fp)
        if not p.is_absolute():
            base = Path(cfg.store_policy.base_dir) if cfg.store_policy.base_dir else Path(default_pst_base_dir())
            p = base / raw_fp
        if p.suffix.lower() != ".pst":
            p = p.with_suffix(".pst")
        final_name = (display_name or "").strip() or p.stem

        conn = self.get_connector()
        mounted = self._open_or_create_store(conn, final_name, str(p))

        if set_active:
            cfg.store_policy.active_store = StoreRef(
                name=mounted.name,
                path=mounted.file_path,
                root_subfolder=cfg.store_policy.active_store.root_subfolder if cfg.store_policy.active_store else "",
                status="active",
            )
            self.save_storage(cfg)

        provisioned: list[str] = []
        if provision_folders:
            provisioned = self.provision_active_store_folders(store_name=mounted.name)

        return {
            "store": mounted.model_dump(),
            "provisioned_folders": provisioned,
            "message": (
                f"Attached '{mounted.name}' ({mounted.file_path}) into Outlook"
                + (f" and provisioned {len(provisioned)} folder(s)." if provisioned else ".")
            ),
        }

    @_locked
    def _name_target_pst(self, stores: list[StoreHealthInfo]) -> bool:
        """Name the target PST after its file when Outlook still shows its default name."""
        cfg = self.storage_config
        active = cfg.store_policy.active_store
        if active is None or active.name.strip().lower() not in DEFAULT_PST_NAMES:
            return False
        path = active.path.strip().lower()
        if not path.endswith(".pst") or not any(s.file_path.strip().lower() == path for s in stores):
            return False
        new_name = self.get_connector().rename_store(active.path, Path(active.path).stem)
        if new_name == active.name:
            return False
        active.name = new_name
        self.save_storage(cfg)
        return True

    def _name_year_psts(self, stores: list[StoreHealthInfo]) -> bool:
        """Name the PSTs in the archive folder after their files while Outlook shows its default name for them."""
        cfg = self.storage_config
        base = os.path.normcase(os.path.abspath(cfg.store_policy.base_dir or default_pst_base_dir()))
        by_name = {sf.store.strip().lower() for sf in cfg.source_folders}  # settings that would no longer find it
        changed = False
        for store in stores:
            path = os.path.normcase(os.path.abspath(store.file_path)) if store.file_path else ""
            name = store.name.strip().lower()
            if (
                store.store_type != "pst"
                or name not in DEFAULT_PST_NAMES
                or name in by_name
                or os.path.dirname(path) != base
                or path in self._named_psts
            ):
                continue
            self._named_psts.add(path)
            changed |= self.get_connector().rename_store(store.file_path, Path(store.file_path).stem) != store.name
        return changed

    @_locked
    def ensure_target_pst(self, stores: list[StoreHealthInfo]) -> Optional[str]:
        """When no PST is the target yet, open this year's PST or create it. Returns what was done.

        A chosen PST whose file is missing is left alone: its drive may only be disconnected, and a second file
        would split the mail.
        """
        cfg = self.storage_config
        policy = cfg.store_policy
        active = policy.active_store
        if self._active_mode != "real" or not policy.auto_create_pst:
            return None
        if active is not None:
            name, path = active.name.strip().lower(), active.path.strip().lower()
            if path.endswith(".pst") or not any(
                s.store_type != "pst" and (s.name.strip().lower() == name or (path and s.file_path.lower() == path))
                for s in stores
            ):
                return None

        existing = find_year_store_file(policy)
        name, path = suggest_next_store(
            policy,
            existing_names=[s.name for s in stores] + [a.name for a in cfg.archive_stores],
            existing_paths=[s.file_path for s in stores] + [a.path for a in cfg.archive_stores],
        )
        if existing:
            name, path = Path(existing).stem, existing
        if self._auto_create_failure and self._auto_create_failure[0] == path:
            raise ValueError(self._auto_create_failure[1])
        try:
            result = self.attach_pst_store(path, name, set_active=True, provision_folders=False)
        except Exception as exc:
            message = (
                f"Could not create the PST '{path}' automatically: {exc} "
                "Choose another folder in Settings, or restart the app to try again."
            )
            self._auto_create_failure = (path, message)
            raise ValueError(message) from exc
        self._auto_create_failure = None
        store_name = result["store"]["name"]
        done = f"{'Opened' if existing else 'Created'} '{path}' and set it as the target for your mail."
        try:
            self.provision_active_store_folders(store_name=store_name)
        except Exception as exc:
            done += f" Its folders could not be created yet: {exc}"
        return done

    def fetch_inbox_mails(
        self,
        source_store: str = "",
        source_path: str = "",
        limit: int = 100,
        force_refresh: bool = False,
        include_dropped: bool = False,
    ) -> list[MailMessage]:
        """Fetch source-folder mails.

        `include_dropped` also lists grabbed/uploaded mails. They are for display and rule suggestions
        only: they may live elsewhere (or nowhere) in Outlook, so they must never be executed on.
        """
        s_store, s_path = self.active_source_folder()
        use_store = source_store or s_store
        use_path = source_path or s_path

        if use_store and is_multi_folder(use_path):
            mails = self._read_many(use_store, use_path, restart=force_refresh)
            return self._with_dropped(mails) if include_dropped else mails
        if not is_multi_folder(s_path) and not isinstance(self._reader, SingleFolderReader):
            self._stop_reader()  # the user left a large source; its remaining folders would only slow Outlook down

        # Use short TTL cache in Real Outlook mode so searches/filters/edits never stall COM
        if (
            not force_refresh
            and self._active_mode == "real"
            and self._inbox_cache is not None
        ):
            ts_cached, c_store, c_path, c_limit, c_mails = self._inbox_cache
            if (
                (time.monotonic() - ts_cached) < self._inbox_cache_ttl_s
                and c_limit >= limit
                and c_store.lower() == use_store.lower()
                and c_path.lower() == use_path.lower()
            ):
                mails = [m.model_copy(deep=True) for m in c_mails[:limit]]
            else:
                mails = self._fetch_inbox_live(use_store, use_path, limit)
        else:
            mails = self._fetch_inbox_live(use_store, use_path, limit)

        return self._with_dropped(mails) if include_dropped else mails

    def list_source_mail_folders(self, store: str, refresh: bool = False) -> list[str]:
        """Folders of a store, remembered because walking a large PST takes long."""
        key = f"{self._active_mode}:{store.casefold()}"
        # The folder picker and the reader often ask at the same time; other stores do not wait for this one
        with self._folder_list_locks.setdefault(key, threading.Lock()):
            if refresh or key not in self._folder_lists:
                self._folder_lists[key] = self.get_connector().list_mail_folders(store)
            return self._folder_lists[key]

    def _read_many(self, store: str, path: str, restart: bool) -> list[MailMessage]:
        """What the background reader has found so far; starts it when this source is not being read yet."""
        limit = max(20, min(500, int(self.storage_config.inbox_limit or 100)))
        with self._reader_lock:
            reader = self._reader
            if reader is None or restart or reader.key != (store.casefold(), path.casefold(), limit):
                shown = self._replaced_reader_mails(store, path, limit)
                reader = self._reader = FolderReader(
                    self.get_connector(), store, path, limit, self.list_source_mail_folders, self._may_read, shown
                )
                started = True
            else:
                started = False
        if started:
            reader.start()
        return reader.mails()

    def _source_mails(self, limit: int, force: bool = False, follow: bool = False) -> list[MailMessage]:
        """Mails to show. In real mode Outlook is read in the background; `follow` only collects its result."""
        store, path = self.active_source_folder()
        if self._active_mode != "real" or is_multi_folder(path):
            return self.fetch_inbox_mails(limit=limit, force_refresh=force)
        with self._reader_lock:
            reader = self._reader
            same = isinstance(reader, SingleFolderReader) and reader.key == (store.casefold(), path.casefold(), limit)
            fresh = same and (
                not reader.finished.is_set()
                or follow
                or (not force and time.monotonic() - reader.finished_at < self._inbox_cache_ttl_s)
            )
            if not fresh:
                shown = self._replaced_reader_mails(store, path, limit)
                reader = self._reader = SingleFolderReader(
                    store,
                    path,
                    limit,
                    lambda: self._fetch_inbox_live(store, path, limit),
                    shown=shown,
                )
        if not fresh:
            reader.start()
        return reader.mails()

    def _source_warnings(self) -> list[str]:
        failure = self._reader.failure if self._reader is not None else None
        return [f"Connector read warning: {failure}"] if failure is not None else []

    def _source_progress(self) -> Optional[dict[str, Any]]:
        reader = self._reader
        progress = None
        if reader is not None and (is_multi_folder(self.active_source_folder()[1]) or not reader.finished.is_set()):
            progress = {**reader.progress(), "paused": not self._may_read.is_set()}
        if self._details_loader.busy and (progress is None or progress["finished"]):
            return {"done": 0, "total": 0, "finished": False, "error": "", "step": "details"}
        return progress

    def _with_dropped(self, mails: list[MailMessage]) -> list[MailMessage]:
        if self.storage_config.connector != "outlook_com":
            return mails
        existing_ids = {m.entry_id for m in mails}
        out = list(mails)
        for dm in list(self._dropped_mail_cache.values()):
            if dm.entry_id not in existing_ids:
                out.insert(0, dm)
        return out

    def _snapshot_key(self) -> tuple[Any, ...]:
        active = self.storage_config.store_policy.active_store
        return (
            self._active_mode,
            str(self.data_dir),
            (active.name, active.path) if active else None,
        )

    def _fetch_inbox_live(self, use_store: str, use_path: str, limit: int) -> list[MailMessage]:
        conn = self.get_connector()
        mails = conn.fetch_mails(
            source_store=use_store,
            source_path=use_path,
            limit=limit,
            fallback_to_default_inbox=True,
        )
        if self._active_mode == "real":
            self._inbox_cache = (time.monotonic(), use_store, use_path, limit, [m.model_copy(deep=True) for m in mails])
        return mails

    def get_edit_state(self) -> dict[str, Any]:
        """Full state after a YAML-only edit: reuses what was last read from Outlook, so the UI never waits for it."""
        if self._loading and self._outlook_snapshot is None:
            return self.get_local_state()  # Outlook is being read for the first time
        return self._build_state(reuse_outlook=True)

    def get_local_state(self) -> dict[str, Any]:
        """The rule tree at once, to show while Outlook is still being reached."""
        return self._build_state(reuse_outlook=True, local_only=True)

    def get_full_state(self, force_refresh_mails: bool = False, reuse_outlook: bool = False) -> dict[str, Any]:
        with self._outlook_jobs_lock:
            self._loading += 1
        try:
            return self._build_state(force_refresh_mails, reuse_outlook)
        finally:
            with self._outlook_jobs_lock:
                self._loading -= 1

    def _last_known_state(self) -> Optional[dict[str, Any]]:
        """State for a busy Outlook: what was read last, instead of an empty list and "not connected"."""
        last = self._last_snapshot
        if last is None or last["key"] != self._snapshot_key():
            return None
        self._outlook_snapshot = last
        state = self.get_edit_state()
        state["warnings"].insert(0, "Outlook is busy, so this shows what was read last. Press ↻ again in a moment.")
        return state

    def _build_state(
        self, force_refresh_mails: bool = False, reuse_outlook: bool = False, local_only: bool = False
    ) -> dict[str, Any]:
        # While Outlook runs rules it answers nothing else; waiting for it would end in "not connected"
        snap = self._outlook_snapshot if reuse_outlook or self.rules_running else None
        if snap is not None and snap["key"] != self._snapshot_key():
            snap = None
        conn = self.get_connector()
        if snap:
            status = snap["status"]
        elif local_only and self._active_mode == "real":
            status = {"connector": "outlook_com", "connected": False, "connecting": True}
        else:
            status = conn.get_status()
        if status.get("busy") and (state := self._last_known_state()):
            return state
        eff_doc, warnings = self.effective_doc()
        doc_warnings = len(warnings)
        personal = self.personal_doc

        mails: list[MailMessage] = []
        source_folders: list[dict[str, str]] = []
        raw_stores: list[Any] = []
        if snap:
            raw_stores = snap["stores"]
            source_folders = snap["sources"]
            warnings.extend(snap["warnings"])
            try:
                limit = max(20, min(500, int(self.storage_config.inbox_limit or 100)))
                mails = self._with_dropped(self._source_mails(limit, follow=True))
                warnings.extend(self._source_warnings())
                # Only opens mails in Outlook when the edit added a rule that needs more than the list shows
                mails = self._hydrate_shown(eff_doc, mails)
            except Exception as exc:
                warnings.append(f"Connector read warning: {exc}")
        elif status.get("connected"):
            try:
                raw_stores = conn.list_stores()
                if self._active_mode == "real":
                    try:
                        if self.ensure_active_store_attached():
                            raw_stores = conn.list_stores()
                    except MissingStoreFileError:
                        pass  # covered by the "not open in Outlook" warning below
                    except TimeoutError:
                        raise  # the calls below would wait behind the one that is stuck
                    except Exception as exc:
                        warnings.append(f"Could not attach the active PST: {exc}")
                source_folders = conn.list_source_folders()
                if self._active_mode == "real":
                    self._auto_discover_real_outlook_defaults(
                        status=status,
                        live_stores=raw_stores,
                        live_sources=source_folders,
                    )
                    try:
                        done = self.ensure_target_pst(raw_stores)
                        if done:
                            warnings.append(done)
                            raw_stores = conn.list_stores()
                    except TimeoutError:
                        raise
                    except Exception as exc:
                        warnings.append(str(exc))
                    try:
                        if self._name_target_pst(raw_stores) | self._name_year_psts(raw_stores):
                            raw_stores = conn.list_stores()
                    except TimeoutError:
                        raise
                    except Exception:
                        pass  # only the shown name; everything works under the default one
                limit = max(20, min(500, int(self.storage_config.inbox_limit or 100)))
                active_ref = self.storage_config.store_policy.active_store
                if active_ref is None:
                    warnings.append(
                        "No PST file is selected for your mail. Create or choose one in Stores & Rescue."
                    )
                elif not self._active_store_is_mounted(raw_stores):
                    warnings.append(
                        f"Active store '{active_ref.name}' is not open in Outlook ({active_ref.path}). "
                        "Attach it or choose another store; rules will not run until then."
                    )
                generation = self._outlook_generation  # the steps above may invalidate what was read before
                outlook_warnings = warnings[doc_warnings:]
                if self._active_mode == "real" and generation == self._outlook_generation:
                    self._outlook_snapshot = {
                        "key": self._snapshot_key(),
                        "status": status,
                        "stores": raw_stores,
                        "sources": source_folders,
                        "warnings": outlook_warnings,
                    }
                    self._last_snapshot = self._outlook_snapshot
                if force_refresh_mails:
                    self._details_loader.retry_failed()
                mails = self._with_dropped(self._source_mails(limit, force=force_refresh_mails))
                warnings.extend(self._source_warnings())
                mails = self._hydrate_shown(eff_doc, mails)
            except Exception as exc:
                if isinstance(exc, TimeoutError) and (state := self._last_known_state()):
                    return state
                if isinstance(exc, TimeoutError) and not raw_stores:
                    status = {**status, "connected": False, "busy": True, "error": str(exc)}
                warnings.append(f"Connector read warning: {exc}")

        cfg = self.storage_config
        stores_info = (
            self.get_enriched_stores(raw_stores=raw_stores)
            if status.get("connected")
            else {
                "stores": [],
                "policy": cfg.store_policy.model_dump(),
                "archive_stores": [a.model_dump() for a in cfg.archive_stores],
                "next_suggested": {"name": "", "path": ""},
                "year_rollover_needed": False,
            }
        )

        dry_run = run_dry_run(eff_doc, mails, active_store_name=self.active_store_name(), me_email=cfg.me)
        hit_map = {item.entry_id: item.model_dump() for item in dry_run.items}
        enriched_mails = []
        for m in mails:
            row = m.model_dump()
            row["match_preview"] = hit_map.get(m.entry_id, {})
            enriched_mails.append(row)

        conflicts = detect_conflicts(eff_doc, dry_run=dry_run)
        compat = analyze_native_compatibility(eff_doc, me_email=cfg.me)
        native_plan = compile_native_rules_plan(eff_doc, me_email=cfg.me)
        runs = self.audit.list_runs(limit=10)

        src_store_name, src_folder_path = self.active_source_folder()
        matched_src = next(
            (sf for sf in source_folders if sf.get("store", "").lower() == src_store_name.lower()),
            None,
        )
        src_store = next(
            (s for s in raw_stores if src_store_name.lower() in (s.name.lower(), s.file_path.lower())), None
        )
        src_norm = normalize_folder_path(src_folder_path).lower()
        if matched_src is None and src_store is None:
            matched_src = source_folders[0] if source_folders else {}  # the reader falls back to it too
        elif matched_src is None or src_norm not in ("", "inbox", "hộp thư đến", matched_src["path"].lower()):
            # A PST without an Inbox, or another folder than the Inbox
            matched_src = {
                "store": src_store_name,
                "path": src_folder_path,
                "file_path": src_store.file_path if src_store else (matched_src or {}).get("file_path", ""),
            }
        active_st_obj = next((s for s in stores_info.get("stores", []) if s.get("is_active")), None)
        active_st_path = (
            (active_st_obj.get("file_path") if active_st_obj else "")
            or (cfg.store_policy.active_store.path if cfg.store_policy.active_store else "")
        )

        return {
            "mode": self._active_mode,
            "data_dir": str(self.data_dir),
            "store_name_problem": getattr(conn, "store_name_problem", ""),
            "file_paths": {
                "personal_rules_yaml": str(self.personal_rules_path.resolve()),
                "storage_config_yaml": str(self.storage_config_path.resolve()),
                "audit_db": str(self.audit.db_path.resolve()),
                "team_yaml_paths": [ts.path for ts in personal.team_sources if ts.enabled],
                "source_store_name": matched_src.get("store") or src_store_name,
                "source_folder_path": matched_src.get("path") or src_folder_path,
                "source_file_path": matched_src.get("file_path", ""),
                "active_store_name": self.active_store_name(),
                "active_store_file_path": active_st_path,
            },
            "status": status,
            "storage_config": cfg.model_dump(),
            "stores_info": stores_info,
            "source_folders": source_folders,
            "source_progress": self._source_progress(),
            "mails": enriched_mails,
            "effective_doc": eff_doc.model_dump(),
            "personal_doc": personal.model_dump(),
            "yaml_text": dump_rules_yaml(eff_doc, include_team_sources=True),
            "personal_yaml_text": dump_rules_yaml(personal, include_team_sources=True),
            "dry_run": dry_run.model_dump(),
            "conflicts": [c.model_dump() for c in conflicts],
            "native_compat": [c.model_dump() for c in compat],
            "native_plan": native_plan,
            "recent_runs": [r.model_dump() for r in runs],
            "warnings": warnings,
        }

    # -----------------------------------------------------------------------
    # Inference & Tree Mutations (Handles both Personal & Team-Override cleanly)
    # -----------------------------------------------------------------------

    def infer_for_drop(
        self,
        mail_ids: list[str],
        target_folder_path: str,
        inline_mails: Optional[list[MailMessage]] = None,
    ) -> list[SuggestedRuleOption]:
        inbox = self.fetch_inbox_mails(limit=200)
        by_id = {m.entry_id: m for m in inbox}
        by_id.update(self._dropped_mail_cache)
        dropped = list(inline_mails or [])
        for mid in mail_ids:
            if mid in by_id:
                dropped.append(by_id[mid])
        # Recipient suggestions need real addresses, not the display names of the fast reader
        dropped = self._hydrate(dropped, lambda m: not m.details_loaded)
        return suggest_rules_for_mails(
            dropped_mails=dropped,
            corpus=inbox,
            target_folder_path=normalize_folder_path(target_folder_path),
            me_email=self.storage_config.me,
        )

    def _is_team_only_branch(self, personal: RulesDocument, folder_path: str) -> bool:
        norm = normalize_folder_path(folder_path)
        if find_node(personal.tree, norm) is not None:
            return False
        eff, _ = self.effective_doc()
        node = find_node(eff.tree, norm)
        return node is not None and node.source_layer in ("team", "team_override")

    def _team_node(self, personal: RulesDocument, folder_path: str) -> Any:
        """The branch as shipped by the team YAML, before any personal change."""
        team_only, _ = build_effective_document(
            RulesDocument(team_sources=personal.team_sources), base_dir=self.data_dir
        )
        return find_node(team_only.tree, folder_path)

    @_locked
    def create_folder_node(self, parent_path: str, name: str) -> tuple[RulesDocument, str]:
        doc = self.personal_doc
        parent_norm = normalize_folder_path(parent_path)
        if parent_norm and find_node(doc.tree, parent_norm) is None:
            # Materialize parent path from team tree into personal tree so subfolder attaches cleanly
            ensure_tree_path(doc.tree, parent_norm)
        add_folder(doc.tree, parent_norm, name)
        created_rel = normalize_folder_path(name)
        created_path = f"{parent_norm}/{created_rel}" if parent_norm else created_rel
        self.save_personal_doc(doc)
        return doc, created_path

    @_locked
    def update_folder_node(
        self,
        folder_path: str,
        new_name: Optional[str] = None,
        enabled: Optional[bool] = None,
        priority: Optional[int] = None,
        clear_priority: bool = False,
        inherit_parent: Optional[bool] = None,
        actions: Optional[ActionConfig] = None,
        remap_folder: Optional[str] = None,
    ) -> RulesDocument:
        doc = self.personal_doc
        norm = normalize_folder_path(folder_path)
        team_node = self._team_node(doc, norm)
        if team_node is not None:
            # Settings of a team branch live in `overrides`, even when personal subfolders sit under it.
            # Only differences are stored, so later team updates still come through.
            if new_name and new_name.strip() != team_node.name:
                raise ValueError("Không thể đổi tên nhánh của Team (hãy dùng remap_folder).")
            ov = doc.overrides.get(norm, BranchOverride())
            personal_node = find_node(doc.tree, norm) or TreeNode(name=team_node.name)
            if enabled is not None:
                ov.enabled = enabled if enabled != team_node.enabled else None
                personal_node.enabled = True
            if clear_priority:
                ov.priority = None
                personal_node.priority = None
            elif priority is not None:
                ov.priority = priority if priority != team_node.priority else None
                personal_node.priority = None
            if inherit_parent is not None:
                ov.inherit_parent = inherit_parent if inherit_parent != team_node.inherit_parent else None
                personal_node.inherit_parent = False
            if actions is not None:
                ov.actions = actions if actions != team_node.actions else None
                personal_node.actions = ActionConfig()
            if remap_folder is not None:
                ov.remap_folder = normalize_folder_path(remap_folder) or None
                personal_node.remapped_folder = None
            doc.overrides[norm] = ov
            self.save_personal_doc(doc)
            return doc

        node = find_node(doc.tree, norm)
        if node is None:
            raise ValueError(f"Không tìm thấy thư mục '{folder_path}'.")
        if new_name and new_name.strip() != node.name:
            rename_folder(doc.tree, norm, new_name.strip())
        if enabled is not None:
            node.enabled = enabled
        if clear_priority:
            node.priority = None
        elif priority is not None:
            node.priority = priority
        if inherit_parent is not None:
            node.inherit_parent = inherit_parent
        if actions is not None:
            node.actions = actions
        if remap_folder is not None:
            node.remapped_folder = normalize_folder_path(remap_folder) or None
        self.save_personal_doc(doc)
        return doc

    @_locked
    def move_folder_node(self, source_path: str, target_parent_path: str) -> RulesDocument:
        doc = self.personal_doc
        move_folder(doc.tree, source_path, target_parent_path)
        self.save_personal_doc(doc)
        return doc

    @_locked
    def remove_folder_node(self, folder_path: str) -> RulesDocument:
        doc = self.personal_doc
        norm = normalize_folder_path(folder_path)
        if self._is_team_only_branch(doc, norm):
            ov = doc.overrides.get(norm, BranchOverride())
            ov.enabled = False
            doc.overrides[norm] = ov
            self.save_personal_doc(doc)
            return doc
        if not delete_folder(doc.tree, norm):
            raise ValueError(f"Không tìm thấy thư mục '{folder_path}'.")
        self.save_personal_doc(doc)
        return doc

    @_locked
    def add_rules_to_folder(
        self,
        folder_path: str,
        raw_rules: list[Any],
        create_subfolder: Optional[str] = None,
        inherit_parent: bool = False,
    ) -> tuple[RulesDocument, str]:
        doc = self.personal_doc
        norm = normalize_folder_path(folder_path)
        entries = [parse_rule_entry(r) for r in raw_rules]

        if create_subfolder:
            sub_clean = create_subfolder.strip().replace("/", "-").replace("\\", "-")
            target_path = f"{norm}/{sub_clean}" if norm else sub_clean
            node = ensure_tree_path(doc.tree, target_path)
            node.inherit_parent = inherit_parent
            existing_keys = {canonical_rule_key(r) for r in node.rules}
            for e in entries:
                if canonical_rule_key(e) not in existing_keys:
                    node.rules.append(e)
                    existing_keys.add(canonical_rule_key(e))
            self.save_personal_doc(doc)
            return doc, target_path

        if self._is_team_only_branch(doc, norm):
            ov = doc.overrides.get(norm, BranchOverride())
            existing_keys = {canonical_rule_key(r) for r in ov.add_rules}
            for e in entries:
                if canonical_rule_key(e) not in existing_keys:
                    e.source_layer = "team_override"
                    ov.add_rules.append(e)
                    existing_keys.add(canonical_rule_key(e))
            doc.overrides[norm] = ov
            self.save_personal_doc(doc)
            return doc, norm

        node = ensure_tree_path(doc.tree, norm)
        existing_keys = {canonical_rule_key(r) for r in node.rules}
        for e in entries:
            if canonical_rule_key(e) not in existing_keys:
                node.rules.append(e)
                existing_keys.add(canonical_rule_key(e))
        self.save_personal_doc(doc)
        return doc, norm

    @_locked
    def update_rule_in_folder(self, folder_path: str, rule_id: str, raw_rule: Any) -> RulesDocument:
        doc = self.personal_doc
        norm = normalize_folder_path(folder_path)
        node = find_node(doc.tree, norm)
        if node is None:
            raise ValueError(f"Không thể sửa trực tiếp rule từ nhánh Team '{folder_path}' (hãy dùng Override hoặc Copy).")
        idx = next((i for i, r in enumerate(node.rules) if r.id == rule_id), None)
        if idx is None:
            raise ValueError(f"Không tìm thấy rule '{rule_id}' trong '{folder_path}'.")
        parsed = parse_rule_entry(raw_rule)
        node.rules[idx] = parsed
        self.save_personal_doc(doc)
        return doc

    @_locked
    def delete_rule_from_folder(self, folder_path: str, rule_id: str) -> RulesDocument:
        doc = self.personal_doc
        norm = normalize_folder_path(folder_path)
        node = find_node(doc.tree, norm)
        if node is not None:
            before = len(node.rules)
            node.rules = [r for r in node.rules if r.id != rule_id]
            if len(node.rules) < before:
                self.save_personal_doc(doc)
                return doc

        # Check if it's an override or team rule
        eff, _ = self.effective_doc()
        eff_node = find_node(eff.tree, norm)
        if eff_node is not None:
            target_rule = next((r for r in eff_node.rules if r.id == rule_id), None)
            if target_rule is not None:
                ov = doc.overrides.get(norm, BranchOverride())
                ov.add_rules = [r for r in ov.add_rules if r.id != rule_id]
                key = canonical_rule_key(target_rule)
                if target_rule.source_layer == "team" and key not in ov.remove_rules:
                    ov.remove_rules.append(key)
                doc.overrides[norm] = ov
                self.save_personal_doc(doc)
                return doc

        raise ValueError(f"Không tìm thấy rule '{rule_id}' trong '{folder_path}'.")

    def _find_effective_rule(self, folder_path: str, rule_id: str) -> tuple[RulesDocument, Any, RuleEntry]:
        eff, _ = self.effective_doc()
        src_norm = normalize_folder_path(folder_path)
        src_node = find_node(eff.tree, src_norm)
        if src_node is None:
            raise ValueError(f"Không tìm thấy thư mục nguồn '{folder_path}'.")
        rule = next((r for r in src_node.rules if r.id == rule_id), None)
        if rule is None:
            raise ValueError(f"Không tìm thấy rule '{rule_id}' trong '{folder_path}'.")
        return eff, src_node, rule

    @_locked
    def move_rule(self, source_path: str, rule_id: str, target_path: str) -> RulesDocument:
        """Move a rule to another folder in the YAML. Mail that is already filed stays where it is."""
        src_norm = normalize_folder_path(source_path)
        dst_norm = normalize_folder_path(target_path)
        if src_norm.lower() == dst_norm.lower():
            return self.personal_doc

        eff, _, rule_snapshot = self._find_effective_rule(src_norm, rule_id)
        if find_node(eff.tree, dst_norm) is None:
            raise ValueError(f"Không tìm thấy thư mục đích '{target_path}'.")

        doc = self.personal_doc
        src_node = find_node(doc.tree, src_norm)
        if (
            src_node is not None
            and find_node(doc.tree, dst_norm) is not None
            and any(r.id == rule_id for r in src_node.rules)
        ):
            move_rule_between_folders(doc.tree, src_norm, rule_id, dst_norm)
            self.save_personal_doc(doc)
            return doc
        # The rule or the target comes from a team file, so this needs an override in the personal layer
        self.delete_rule_from_folder(src_norm, rule_id)
        updated_doc, _ = self.add_rules_to_folder(dst_norm, [rule_snapshot.model_copy(deep=True)])
        return updated_doc

    @_locked
    def save_raw_personal_yaml(self, yaml_text: str) -> RulesDocument:
        parsed = parse_rules_yaml(yaml_text, source_layer="personal", strict=True)
        self.save_personal_doc(parsed)
        return parsed

    # -----------------------------------------------------------------------
    # Team Sources, Export & Import Diff
    # -----------------------------------------------------------------------

    @_locked
    def update_team_sources(self, sources: list[TeamSource]) -> RulesDocument:
        doc = self.personal_doc
        doc.team_sources = sources
        self.save_personal_doc(doc)
        return doc

    def export_yaml(
        self,
        branch_path: str = "",
        sanitize_me: bool = True,
        export_name: Optional[str] = None,
    ) -> dict[str, Any]:
        eff_doc, _ = self.effective_doc()
        yaml_text, sanitized_count = export_branch_yaml(
            eff_doc,
            branch_path=branch_path,
            sanitize_me=sanitize_me,
            me_email=self.storage_config.me,
            export_name=export_name,
        )
        slug = normalize_folder_path(branch_path).replace("/", "_").replace(" ", "_") or "all_rules"
        return {
            "filename": f"mail_rules_{slug}.yaml",
            "branch_path": normalize_folder_path(branch_path),
            "sanitized_count": sanitized_count,
            "yaml_text": yaml_text,
        }

    def preview_import(self, yaml_text: str, mount_under: str = "") -> ImportDiffReport:
        eff_doc, _ = self.effective_doc()
        return preview_import_yaml(eff_doc, yaml_text, mount_under=mount_under)

    def apply_import(
        self,
        yaml_text: str,
        mount_under: str = "",
        strategy: str = "merge",
        provision_folders: bool = True,
    ) -> dict[str, Any]:
        with self.lock:
            updated, diff = apply_import_yaml(
                self.personal_doc,
                yaml_text,
                mount_under=mount_under,
                strategy=strategy,
            )
            self.save_personal_doc(updated)
        # Without the lock: the tree stays editable while Outlook creates the folders
        provisioned: list[str] = []
        provision_error = None
        if provision_folders:
            try:
                provisioned = self.provision_active_store_folders()
            except Exception as exc:
                # The rules are already saved, so this must not look like a failed import
                provision_error = str(exc)
        return {
            "diff": diff.model_dump(),
            "provisioned_folders": provisioned,
            "provision_error": provision_error,
        }

    # -----------------------------------------------------------------------
    # Moving mail (split by year) & 1-Click Undo
    # -----------------------------------------------------------------------

    @contextmanager
    def _exclusive_run(self) -> Iterator[None]:
        if not self._run_lock.acquire(blocking=False):
            raise RunBusyError()
        try:
            yield
        finally:
            self._run_lock.release()

    def _run_moves(
        self,
        jobs: list[MoveJob],
        run_prefix: str,
        source_folder: str,
        total_scanned: int,
        errors: Optional[list[str]] = None,
        root_subfolder: Optional[str] = None,
        store_label: str = "",
        on_progress: Optional[Callable[[MoveJob, bool], None]] = None,
        should_stop: Optional[Callable[[], bool]] = None,
        check: Optional[Callable[[MoveJob], None]] = None,
    ) -> ExecutionRunSummary:
        """Move/copy mails one by one, persisting each undo record as soon as the mail has moved.

        `root_subfolder=None` means the one configured for the active store. `store_label` is the store shown in
        the history when jobs carry their own `target_store`. `on_progress` gets each job and whether it moved.
        `check` runs right before each move and raises when that mail must stay.
        """
        conn = self.get_connector()
        audit = self.audit
        errors = list(errors or [])
        summary = ExecutionRunSummary(
            run_id=f"{run_prefix}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}",
            timestamp=datetime.now().isoformat(timespec="seconds"),
            connector=self.storage_config.connector,
            source_folder=source_folder,
            active_store=store_label or self.active_store_name(),
            total_scanned=total_scanned,
            total_moved=0,
            status="running",
        )
        if jobs or errors:
            audit.save_run(summary)

        def _record(job: MoveJob, result: tuple[str, str, str]) -> ExecutionMoveRecord:
            new_eid, new_sid, resolved_target = result
            actions = job.actions
            return ExecutionMoveRecord(
                run_id=summary.run_id,
                old_entry_id=job.mail.entry_id,
                old_store_id=job.mail.store_id,
                old_folder_path=job.mail.folder_path,
                new_entry_id=new_eid,
                new_store_id=new_sid,
                new_folder_path=resolved_target,
                subject=job.mail.subject,
                sender_email=job.mail.sender_email,
                matched_folder=job.matched_folder,
                matched_rule_label=job.rule_label,
                action_summary=job.summary,
                operation="copy" if actions.copy_instead else ("move" if actions.move_to_folder else "in_place"),
            )

        def _record_late(job: MoveJob, fut: Any) -> None:
            if not fut.cancelled() and fut.exception() is None:
                audit.add_record(_record(job, fut.result()))
                self.invalidate_inbox_cache()

        root_sub = self.active_root_subfolder() if root_subfolder is None else root_subfolder
        stopped = False
        with self.outlook_first():
            for job in jobs:
                if should_stop is not None and should_stop():
                    stopped = True
                    break
                where = f"'{job.mail.subject}' -> '{job.target_folder_path}'"
                try:
                    if check is not None:
                        check(job)
                    result = conn.move_mail(
                        mail=job.mail,
                        target_store_name=job.target_store or summary.active_store,
                        target_folder_path=job.target_folder_path,
                        actions=job.actions,
                        root_subfolder=root_sub,
                    )
                except OperationPendingError as exc:
                    # Outlook is stuck on this mail: stop here, but still log the move if it completes later
                    exc.future.add_done_callback(functools.partial(_record_late, job))
                    errors.append(f"{where}: {exc} Run stopped.")
                    break
                except Exception as exc:
                    errors.append(f"{where}: {exc}")
                    if on_progress is not None:
                        on_progress(job, False)
                    continue
                rec = _record(job, result)
                audit.add_record(rec)
                summary.records.append(rec)
                warning = conn.pop_move_warning()
                if warning:
                    errors.append(f"{where}: {warning}")
                if rec.operation == "move":
                    self._dropped_mail_cache.pop(job.mail.entry_id, None)
                if on_progress is not None:
                    on_progress(job, True)

        summary.total_moved = len(summary.records)
        summary.total_errors = len(errors)
        summary.errors = errors
        summary.status = "stopped" if stopped else ("completed_with_errors" if errors else "completed")
        audit.finish_run(summary.run_id, summary.status, summary.total_errors)
        self.invalidate_inbox_cache()
        return summary

    def undo_run(self, run_id: str) -> dict[str, Any]:
        with self._exclusive_run(), self.outlook_first():
            run = self.audit.get_run(run_id)
            if run is None:
                raise ValueError(f"Không tìm thấy lịch sử chạy '{run_id}'.")
            conn = self.get_connector()
            restored = 0
            failed: list[str] = []
            audit = self.audit

            def _mark_late(record_id: Optional[int], fut: Any) -> None:
                if record_id is not None and not fut.cancelled() and fut.exception() is None:
                    audit.mark_record_undone(record_id)
                    self.invalidate_inbox_cache()

            for rec in run.records:
                if rec.undone:
                    continue
                try:
                    if rec.operation == "copy":
                        # The original never left its folder, so undoing means removing the copy
                        if not conn.delete_copied_mail(rec.new_entry_id, rec.new_store_id):
                            raise ValueError("the copy was not found")
                    else:
                        conn.restore_moved_mail(
                            new_entry_id=rec.new_entry_id,
                            new_store_id=rec.new_store_id,
                            old_store_id=rec.old_store_id,
                            old_folder_path=rec.old_folder_path,
                        )
                except OperationPendingError as exc:
                    # Outlook is stuck on this mail: stop, but still log it as restored if it completes later
                    exc.future.add_done_callback(functools.partial(_mark_late, rec.id))
                    failed.append(f"'{rec.subject}' in '{rec.new_folder_path}': {exc} Undo stopped.")
                    break
                except Exception as exc:
                    failed.append(f"'{rec.subject}' in '{rec.new_folder_path}' was not restored: {exc}")
                    continue
                if rec.id is not None:
                    audit.mark_record_undone(rec.id)
                restored += 1
            if restored > 0 and not failed:
                audit.mark_run_undone(run_id)
            self.invalidate_inbox_cache()
            return {
                "run_id": run_id,
                "restored": restored,
                "failed": failed,
            }

    # -----------------------------------------------------------------------
    # Store Lifecycle: Provision, Rotate / Emergency Failover, Rescue Old PST
    # -----------------------------------------------------------------------

    def provision_active_store_folders(self, store_name: Optional[str] = None) -> list[str]:
        if store_name is None:
            self.ensure_active_store_attached()
        eff_doc, _ = self.effective_doc()
        conn = self.get_connector()
        target_store = store_name or self.active_store_name()
        root_sub = self.active_root_subfolder()
        paths = [node.remapped_folder or fpath for fpath, node, _, _ in iter_tree(eff_doc.tree) if node.enabled]
        with self.outlook_first():
            return conn.ensure_folder_paths(target_store, paths, root_subfolder=root_sub)

    @_locked
    def rotate_store(
        self,
        new_store_name: Optional[str] = None,
        new_store_path: Optional[str] = None,
        reason: str = "yearly_or_size_rotation",
        mark_old_corrupted: bool = False,
    ) -> dict[str, Any]:
        cfg = self.storage_config
        conn = self.get_connector()
        raw_stores = conn.list_stores()

        suggested_name, suggested_path = suggest_next_store(
            cfg.store_policy,
            existing_names=[s.name for s in raw_stores] + [a.name for a in cfg.archive_stores],
            existing_paths=[s.file_path for s in raw_stores] + [a.path for a in cfg.archive_stores],
        )
        final_name = (new_store_name or "").strip() or suggested_name
        final_path = (new_store_path or "").strip() or suggested_path

        # 1. Create & mount new Unicode PST store
        mounted = self._open_or_create_store(conn, final_name, final_path)

        # 2. Update local storage config (old active -> archive_stores)
        updated_cfg = record_rotation_in_config(
            cfg,
            new_store_name=mounted.name,
            new_store_path=mounted.file_path,
            reason=reason,
            mark_old_corrupted=mark_old_corrupted,
        )
        self.save_storage(updated_cfg)

        # 3. Provision 100% of YAML folder tree in the new PST store
        provisioned = self.provision_active_store_folders(store_name=mounted.name)

        return {
            "new_store": mounted.model_dump(),
            "provisioned_folders": provisioned,
            "message": (
                f"Created and activated new store '{mounted.name}' ({mounted.file_path}), "
                f"and provisioned {len(provisioned)} folder(s) from YAML."
            ),
        }

    @_locked
    def rescue_scan_store_folders(self, store_name: str, apply_to_yaml: bool = False) -> dict[str, Any]:
        conn = self.get_connector()
        paths = conn.list_store_folder_tree(store_name)
        added: list[str] = []
        if apply_to_yaml and paths:
            doc = self.personal_doc
            for p in paths:
                if find_node(doc.tree, p) is None:
                    ensure_tree_path(doc.tree, p)
                    added.append(p)
            self.save_personal_doc(doc)
        return {
            "store_name": store_name,
            "folder_paths": paths,
            "added_to_yaml": added,
        }

    def ingest_uploaded_mail(self, filename: str, raw_bytes: bytes) -> MailMessage:
        conn = self.get_connector()
        mail = conn.ingest_mail_file(filename, raw_bytes)
        self._dropped_mail_cache[mail.entry_id] = mail
        if isinstance(conn, SandboxConnector):
            conn.add_dropped_mail(mail)
        return mail

    def close(self) -> None:
        self.year_split.close()
        if self._outlook is not None:
            self._outlook.close()
