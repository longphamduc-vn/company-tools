"""Central workspace state manager coordinating YAML docs, Storage Policy, Audit Log, and Connectors."""

from __future__ import annotations

import uuid
from datetime import date, datetime
import email.utils
import time
from pathlib import Path
from typing import Any, Optional

from ..connectors.base import MailConnector
from ..connectors.outlook_com import OutlookCOMConnector
from ..connectors.sandbox import SandboxConnector
from .audit_log import AuditLogStore
from .conflict_detector import analyze_native_compatibility, compile_native_rules_plan, detect_conflicts
from .inference import suggest_rules_for_mails
from .models import (
    ActionConfig,
    BranchOverride,
    DryRunReport,
    ExecutionMoveRecord,
    ExecutionRunSummary,
    ImportDiffReport,
    MailAttachmentInfo,
    MailDetail,
    MailMessage,
    RescuedOutlookRule,
    RuleEntry,
    RulesDocument,
    SourceFolderConfig,
    StorageLocalConfig,
    StorePolicy,
    StoreRef,
    SuggestedRuleOption,
    TeamSource,
    TreeMetadata,
)
from .rule_engine import evaluate_rule_entry, match_mail, run_dry_run
from .store_manager import (
    default_pst_base_dir,
    detect_year_rollover_needed,
    evaluate_store_health,
    record_rotation_in_config,
    scan_disk_pst_files,
    suggest_next_store,
)
from .yaml_store import (
    add_folder,
    apply_import_yaml,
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
    rule_display_label,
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

        self._sandbox = SandboxConnector()
        self._outlook: Optional[OutlookCOMConnector] = None
        self._dropped_mail_cache: dict[str, MailMessage] = {}
        self._inbox_cache: Optional[tuple[float, str, str, list[MailMessage]]] = None
        self._inbox_cache_ttl_s: float = 15.0

        self._active_mode: str = "demo" if mode == "demo" else "real"
        self._bind_profile_dir()

    def invalidate_inbox_cache(self) -> None:
        self._inbox_cache = None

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
            self.personal_rules_path.write_text(
                STARTER_RULES_YAML if is_demo else EMPTY_REAL_RULES_YAML,
                encoding="utf-8",
            )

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

        changed = False
        if (not cfg.me or cfg.me.strip().lower() == "nguyenvana@company.com") and st.get("primary_smtp"):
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
                    and cfg.source_folders[0].store.strip().lower() not in valid_store_names
                )
            )
            if src_missing:
                sources = live_sources if live_sources is not None else conn.list_source_folders()
                if sources:
                    # sources[0] is guaranteed to be Default Store (✓)
                    cfg.source_folders = [SourceFolderConfig(store=sources[0]["store"], path=sources[0]["path"])]
                    changed = True

            # Heal empty OR stale active_store (e.g. removed PST or old sandbox Mail_2027_01)
            active_ref = cfg.store_policy.active_store
            active_valid = bool(
                active_ref
                and (
                    active_ref.name.strip().lower() in valid_store_names
                    or (active_ref.path and active_ref.path.strip().lower() in valid_store_paths)
                )
            )
            if not active_valid:
                pst_stores = [s for s in stores if s.store_type == "pst" and s.status != "error"]
                if pst_stores:
                    pick = sorted(pst_stores, key=lambda s: s.name.lower())[-1]
                    cfg.store_policy.active_store = StoreRef(name=pick.name, path=pick.file_path, status="active")
                    changed = True
                elif stores:
                    default_st = next((s for s in stores if s.is_default), stores[0])
                    cfg.store_policy.active_store = StoreRef(
                        name=default_st.name, path=default_st.file_path, status="active"
                    )
                    changed = True
        except Exception:
            pass
        if changed:
            self.save_storage(cfg)
            self.invalidate_inbox_cache()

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
                body_text=m.body_preview,
                body_html="",
                has_attachment=m.has_attachment or bool(atts),
                attachments=atts,
                is_read=m.is_read,
                categories=list(m.categories),
            )
        return self.get_connector().get_mail_detail(entry_id=entry_id, store_id=store_id)

    def open_mail_in_client(self, entry_id: str, store_id: str = "") -> bool:
        return self.get_connector().open_mail_in_client(entry_id=entry_id, store_id=store_id)

    def ensure_active_store_attached(self) -> Optional[dict[str, Any]]:
        """Auto-attach the configured active .pst file into Outlook if auto_attach_pst is enabled and unmounted."""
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
        info = conn.create_and_mount_store(active.name or Path(active.path).stem, active.path)
        return info.model_dump()

    def attach_pst_store(
        self,
        file_path: str,
        display_name: str = "",
        set_active: bool = True,
        provision_folders: bool = True,
    ) -> dict[str, Any]:
        """Attach an existing .pst file (or create & attach a new Unicode .pst) into Outlook."""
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
        mounted = conn.create_and_mount_store(final_name, str(p))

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

    def fetch_inbox_mails(
        self,
        source_store: str = "",
        source_path: str = "",
        limit: int = 100,
        force_refresh: bool = False,
    ) -> list[MailMessage]:
        s_store, s_path = self.active_source_folder()
        use_store = source_store or s_store
        use_path = source_path or s_path

        # Use short TTL cache in Real Outlook mode so searches/filters/edits never stall COM
        if (
            not force_refresh
            and self._active_mode == "real"
            and self._inbox_cache is not None
        ):
            ts_cached, c_store, c_path, c_mails = self._inbox_cache
            if (
                (time.monotonic() - ts_cached) < self._inbox_cache_ttl_s
                and c_store.lower() == use_store.lower()
                and c_path.lower() == use_path.lower()
            ):
                mails = [m.model_copy(deep=True) for m in c_mails[:limit]]
            else:
                mails = self._fetch_inbox_live(use_store, use_path, limit)
        else:
            mails = self._fetch_inbox_live(use_store, use_path, limit)

        # Include any uploaded dropped files when running in Outlook mode too
        if self.storage_config.connector == "outlook_com" and self._dropped_mail_cache:
            existing_ids = {m.entry_id for m in mails}
            for dm in self._dropped_mail_cache.values():
                if dm.entry_id not in existing_ids:
                    mails.insert(0, dm)
        return mails

    def _fetch_inbox_live(self, use_store: str, use_path: str, limit: int) -> list[MailMessage]:
        conn = self.get_connector()
        mails = conn.fetch_mails(
            source_store=use_store,
            source_path=use_path,
            limit=limit,
            fallback_to_default_inbox=True,
        )
        if self._active_mode == "real":
            self._inbox_cache = (time.monotonic(), use_store, use_path, [m.model_copy(deep=True) for m in mails])
        return mails

    def get_full_state(self, force_refresh_mails: bool = False) -> dict[str, Any]:
        conn = self.get_connector()
        status = conn.get_status()
        eff_doc, warnings = self.effective_doc()
        personal = self.personal_doc

        mails: list[MailMessage] = []
        source_folders: list[dict[str, str]] = []
        raw_stores: list[Any] = []
        if status.get("connected"):
            try:
                raw_stores = conn.list_stores()
                source_folders = conn.list_source_folders()
                if self._active_mode == "real":
                    self._auto_discover_real_outlook_defaults(
                        status=status,
                        live_stores=raw_stores,
                        live_sources=source_folders,
                    )
                limit = max(20, min(500, int(self.storage_config.inbox_limit or 100)))
                mails = self.fetch_inbox_mails(limit=limit, force_refresh=force_refresh_mails)
            except Exception as exc:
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
        compat = analyze_native_compatibility(eff_doc)
        native_plan = compile_native_rules_plan(eff_doc, me_email=cfg.me)
        runs = self.audit.list_runs(limit=10)

        src_store_name, src_folder_path = self.active_source_folder()
        matched_src = next(
            (sf for sf in source_folders if sf.get("store", "").lower() == src_store_name.lower()),
            source_folders[0] if source_folders else {},
        )
        active_st_obj = next((s for s in stores_info.get("stores", []) if s.get("is_active")), None)
        active_st_path = (
            (active_st_obj.get("file_path") if active_st_obj else "")
            or (cfg.store_policy.active_store.path if cfg.store_policy.active_store else "")
        )

        return {
            "mode": self._active_mode,
            "data_dir": str(self.data_dir),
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
        if self._is_team_only_branch(doc, norm):
            ov = doc.overrides.get(norm, BranchOverride())
            if enabled is not None:
                ov.enabled = enabled
            if priority is not None:
                ov.priority = priority
            if clear_priority:
                ov.priority = None
            if remap_folder is not None:
                ov.remap_folder = normalize_folder_path(remap_folder) or None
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

    def move_folder_node(self, source_path: str, target_parent_path: str) -> RulesDocument:
        doc = self.personal_doc
        move_folder(doc.tree, source_path, target_parent_path)
        self.save_personal_doc(doc)
        return doc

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

    @staticmethod
    def _parse_mail_date(received_at: str) -> Optional[date]:
        text = (received_at or "").strip()
        if not text:
            return None
        # Try ISO prefix YYYY-MM-DD first
        if len(text) >= 10 and text[4] == "-" and text[7] == "-":
            try:
                return date.fromisoformat(text[:10])
            except ValueError:
                pass
        try:
            dt = email.utils.parsedate_to_datetime(text)
            return dt.date()
        except Exception:
            return None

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

    def _collect_migration_candidates(
        self,
        eff: RulesDocument,
        source_node: Any,
        source_path: str,
        rule: RuleEntry,
        since_date: Optional[str] = None,
        include_inbox: bool = False,
        limit: int = 500,
    ) -> tuple[str, list[MailMessage], list[MailMessage]]:
        """Scan Active Store's old folder (and optionally Inbox) for existing emails matching `rule`."""
        cfg = self.storage_config
        conn = self.get_connector()
        active_store = self.active_store_name()
        root_sub = self.active_root_subfolder()

        src_rel = normalize_folder_path(source_node.remapped_folder or source_path)
        old_store_folder = normalize_folder_path(f"{root_sub}/{src_rel}" if root_sub else src_rel)

        cutoff: Optional[date] = None
        if since_date and since_date.strip():
            cutoff = date.fromisoformat(since_date.strip()[:10])

        def _filter_matches(raw_mails: list[MailMessage]) -> list[MailMessage]:
            matched: list[MailMessage] = []
            for m in raw_mails:
                if not evaluate_rule_entry(rule, m, eff.variables, me_email=cfg.me):
                    continue
                if cutoff is not None:
                    m_date = self._parse_mail_date(m.received_at)
                    if m_date is not None and m_date < cutoff:
                        continue
                matched.append(m)
            return matched

        # Missing folder on active store simply means 0 historical emails there
        try:
            old_folder_raw = conn.fetch_mails(
                source_store=active_store,
                source_path=old_store_folder,
                limit=limit,
                fallback_to_default_inbox=False,
            )
        except Exception:
            old_folder_raw = []
        old_matches = _filter_matches(old_folder_raw)

        inbox_matches: list[MailMessage] = []
        if include_inbox:
            try:
                inbox_raw = self.fetch_inbox_mails(limit=limit)
                inbox_matches = _filter_matches(inbox_raw)
            except Exception:
                inbox_matches = []

        return old_store_folder, old_matches, inbox_matches

    def preview_move_rule(
        self,
        source_path: str,
        rule_id: str,
        target_path: str,
        since_date: Optional[str] = None,
        include_inbox: bool = False,
    ) -> dict[str, Any]:
        """Dry-run preview before moving a rule/address to another folder."""
        src_norm = normalize_folder_path(source_path)
        dst_norm = normalize_folder_path(target_path)
        eff, src_node, rule = self._find_effective_rule(src_norm, rule_id)
        if find_node(eff.tree, dst_norm) is None:
            raise ValueError(f"Không tìm thấy thư mục đích '{target_path}'.")

        old_store_folder, old_matches, inbox_matches = self._collect_migration_candidates(
            eff=eff,
            source_node=src_node,
            source_path=src_norm,
            rule=rule,
            since_date=since_date,
            include_inbox=include_inbox,
        )
        all_candidates = [*old_matches, *inbox_matches]
        return {
            "source_path": src_norm,
            "target_path": dst_norm,
            "rule_id": rule.id,
            "rule_label": rule_display_label(rule),
            "active_store": self.active_store_name(),
            "old_store_folder": old_store_folder,
            "since_date": since_date or "",
            "include_inbox": include_inbox,
            "old_folder_match_count": len(old_matches),
            "inbox_match_count": len(inbox_matches),
            "total_match_count": len(all_candidates),
            "sample_mails": [
                {
                    "entry_id": m.entry_id,
                    "subject": m.subject,
                    "sender_email": m.sender_email,
                    "sender_name": m.sender_name,
                    "received_at": m.received_at,
                    "source_location": f"{m.store_name}/{m.folder_path}",
                }
                for m in all_candidates[:50]
            ],
        }

    def move_rule(
        self,
        source_path: str,
        rule_id: str,
        target_path: str,
        migrate_existing: bool = False,
        since_date: Optional[str] = None,
        include_inbox: bool = False,
    ) -> tuple[RulesDocument, Optional[ExecutionRunSummary]]:
        src_norm = normalize_folder_path(source_path)
        dst_norm = normalize_folder_path(target_path)
        if src_norm.lower() == dst_norm.lower():
            return self.personal_doc, None

        # Resolve rule & optional migration candidates BEFORE mutating YAML
        eff, src_node, rule_snapshot = self._find_effective_rule(src_norm, rule_id)
        dst_eff_node = find_node(eff.tree, dst_norm)
        if dst_eff_node is None:
            raise ValueError(f"Không tìm thấy thư mục đích '{target_path}'.")

        migration_mails: list[MailMessage] = []
        old_store_folder = src_norm
        if migrate_existing:
            old_store_folder, old_matches, inbox_matches = self._collect_migration_candidates(
                eff=eff,
                source_node=src_node,
                source_path=src_norm,
                rule=rule_snapshot,
                since_date=since_date,
                include_inbox=include_inbox,
            )
            migration_mails = [*old_matches, *inbox_matches]

        # 1. Move rule inside YAML (same-layer or cross-layer override)
        doc = self.personal_doc
        src_node_p = find_node(doc.tree, src_norm)
        dst_node_p = find_node(doc.tree, dst_norm)
        if src_node_p is not None and dst_node_p is not None and any(r.id == rule_id for r in src_node_p.rules):
            move_rule_between_folders(doc.tree, src_norm, rule_id, dst_norm)
            self.save_personal_doc(doc)
            updated_doc = doc
        else:
            self.delete_rule_from_folder(src_norm, rule_id)
            updated_doc, _ = self.add_rules_to_folder(dst_norm, [rule_snapshot.model_copy(deep=True)])

        if not migrate_existing:
            return updated_doc, None

        # 2. Retroactively move matched old emails on Active Store (+ optional Inbox) & record in SQLite Undo Log
        cfg = self.storage_config
        conn = self.get_connector()
        active_store = self.active_store_name()
        root_sub = self.active_root_subfolder()
        target_rel = normalize_folder_path(dst_eff_node.remapped_folder or dst_norm)
        move_actions = ActionConfig(move_to_folder=True, copy_instead=False, stop_processing=True)

        run_id = f"mig_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        records: list[ExecutionMoveRecord] = []
        errors: list[str] = []
        rlabel = rule_display_label(rule_snapshot)

        for mail in migration_mails:
            try:
                new_eid, new_sid, resolved_target = conn.move_mail(
                    mail=mail,
                    target_store_name=active_store,
                    target_folder_path=target_rel,
                    actions=move_actions,
                    root_subfolder=root_sub,
                )
                records.append(
                    ExecutionMoveRecord(
                        run_id=run_id,
                        old_entry_id=mail.entry_id,
                        old_store_id=mail.store_id,
                        old_folder_path=mail.folder_path,
                        new_entry_id=new_eid,
                        new_store_id=new_sid,
                        new_folder_path=resolved_target,
                        subject=mail.subject,
                        sender_email=mail.sender_email,
                        matched_folder=dst_norm,
                        matched_rule_label=f"Di trú rule: {rlabel}",
                        action_summary=f"Migrate {old_store_folder} -> {resolved_target}",
                    )
                )
            except Exception as exc:
                errors.append(f"'{mail.subject}': {exc}")

        summary = ExecutionRunSummary(
            run_id=run_id,
            timestamp=datetime.now().isoformat(timespec="seconds"),
            connector=cfg.connector,
            source_folder=f"Migrate ({rlabel}): {src_norm} -> {dst_norm}",
            active_store=active_store,
            total_scanned=len(migration_mails),
            total_moved=len(records),
            total_errors=len(errors),
            status="completed_with_errors" if errors else "completed",
            errors=errors,
            records=records,
        )
        if records or errors:
            self.audit.save_run(summary)
        self.invalidate_inbox_cache()
        return updated_doc, summary

    def save_raw_personal_yaml(self, yaml_text: str) -> RulesDocument:
        parsed = parse_rules_yaml(yaml_text, source_layer="personal")
        self.save_personal_doc(parsed)
        return parsed

    # -----------------------------------------------------------------------
    # Team Sources, Export & Import Diff
    # -----------------------------------------------------------------------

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
        updated, diff = apply_import_yaml(
            self.personal_doc,
            yaml_text,
            mount_under=mount_under,
            strategy=strategy,
        )
        self.save_personal_doc(updated)
        provisioned: list[str] = []
        if provision_folders:
            provisioned = self.provision_active_store_folders()
        return {
            "diff": diff.model_dump(),
            "provisioned_folders": provisioned,
        }

    # -----------------------------------------------------------------------
    # Execution (Dry-Run, Local Rule Runner, 1-Click Undo)
    # -----------------------------------------------------------------------

    def execute_dry_run(self, source_store: str = "", source_path: str = "") -> dict[str, Any]:
        eff_doc, warnings = self.effective_doc()
        mails = self.fetch_inbox_mails(source_store=source_store, source_path=source_path, limit=200)
        report = run_dry_run(eff_doc, mails, active_store_name=self.active_store_name(), me_email=self.storage_config.me)
        conflicts = detect_conflicts(eff_doc, dry_run=report)
        return {
            "dry_run": report.model_dump(),
            "conflicts": [c.model_dump() for c in conflicts],
            "warnings": warnings,
        }

    def execute_rules(
        self,
        source_store: str = "",
        source_path: str = "",
        only_entry_ids: Optional[list[str]] = None,
    ) -> ExecutionRunSummary:
        self.ensure_active_store_attached()
        eff_doc, _ = self.effective_doc()
        cfg = self.storage_config
        conn = self.get_connector()
        s_store, s_path = self.active_source_folder()
        use_store = source_store or s_store
        use_path = source_path or s_path
        active_store = self.active_store_name()
        root_sub = self.active_root_subfolder()

        mails = self.fetch_inbox_mails(source_store=use_store, source_path=use_path, limit=200)
        if only_entry_ids:
            want = set(only_entry_ids)
            mails = [m for m in mails if m.entry_id in want]

        run_id = f"run_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        records: list[ExecutionMoveRecord] = []
        errors: list[str] = []

        for mail in mails:
            hits = match_mail(eff_doc, mail, me_email=cfg.me)
            if not hits:
                continue
            primary = hits[0]
            try:
                new_eid, new_sid, resolved_target = conn.move_mail(
                    mail=mail,
                    target_store_name=active_store,
                    target_folder_path=primary.target_folder_path,
                    actions=primary.actions,
                    root_subfolder=root_sub,
                )
                act_parts = ["Copy" if primary.actions.copy_instead else "Move"]
                if primary.actions.mark_read:
                    act_parts.append("MarkRead")
                if primary.actions.flag:
                    act_parts.append("Flag")
                if primary.actions.category:
                    act_parts.append(f"Cat:{primary.actions.category}")

                records.append(
                    ExecutionMoveRecord(
                        run_id=run_id,
                        old_entry_id=mail.entry_id,
                        old_store_id=mail.store_id,
                        old_folder_path=mail.folder_path,
                        new_entry_id=new_eid,
                        new_store_id=new_sid,
                        new_folder_path=resolved_target,
                        subject=mail.subject,
                        sender_email=mail.sender_email,
                        matched_folder=primary.folder_path,
                        matched_rule_label=primary.rule_label,
                        action_summary=" + ".join(act_parts),
                    )
                )
            except Exception as exc:
                errors.append(f"'{mail.subject}' -> '{primary.target_folder_path}': {exc}")

        summary = ExecutionRunSummary(
            run_id=run_id,
            timestamp=datetime.now().isoformat(timespec="seconds"),
            connector=cfg.connector,
            source_folder=f"{use_store}/{use_path}".strip("/"),
            active_store=active_store,
            total_scanned=len(mails),
            total_moved=len(records),
            total_errors=len(errors),
            status="completed_with_errors" if errors else "completed",
            errors=errors,
            records=records,
        )
        if records or errors:
            self.audit.save_run(summary)
        self.invalidate_inbox_cache()
        return summary

    def undo_run(self, run_id: str) -> dict[str, Any]:
        run = self.audit.get_run(run_id)
        if run is None:
            raise ValueError(f"Không tìm thấy lịch sử chạy '{run_id}'.")
        conn = self.get_connector()
        restored = 0
        failed: list[str] = []
        for rec in run.records:
            if rec.undone:
                continue
            ok = conn.undo_move(
                new_entry_id=rec.new_entry_id,
                new_store_id=rec.new_store_id,
                old_store_id=rec.old_store_id,
                old_folder_path=rec.old_folder_path,
            )
            if ok:
                if rec.id is not None:
                    self.audit.mark_record_undone(rec.id)
                restored += 1
            else:
                failed.append(f"Không tìm thấy mail '{rec.subject}' tại '{rec.new_folder_path}'.")
        if restored > 0 and not failed:
            self.audit.mark_run_undone(run_id)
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
        created: list[str] = []
        for fpath, node, _, _ in iter_tree(eff_doc.tree):
            if not node.enabled:
                continue
            resolved = conn.ensure_folder_path(target_store, node.remapped_folder or fpath, root_subfolder=root_sub)
            created.append(resolved)
        return created

    def rotate_store(
        self,
        new_store_name: Optional[str] = None,
        new_store_path: Optional[str] = None,
        reason: str = "yearly_or_size_rotation",
        mark_old_corrupted: bool = False,
        rebuild_native_rules: bool = False,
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
        mounted = conn.create_and_mount_store(final_name, final_path)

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

        # 4. Optionally rebuild Native Outlook Rules pointing to the new store
        native_result = None
        if rebuild_native_rules:
            eff_doc, _ = self.effective_doc()
            native_result = conn.sync_native_rules(
                eff_doc,
                target_store_name=mounted.name,
                root_subfolder=self.active_root_subfolder(),
                dry_run=False,
                me_email=cfg.me,
            )

        return {
            "new_store": mounted.model_dump(),
            "provisioned_folders": provisioned,
            "native_sync": native_result,
            "message": (
                f"Created and activated new store '{mounted.name}' ({mounted.file_path}), "
                f"and provisioned {len(provisioned)} folder(s) from YAML."
            ),
        }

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

    def rescue_inspect_native_rules(self) -> dict[str, Any]:
        conn = self.get_connector()
        supported, msg, rules = conn.inspect_existing_native_rules()
        return {
            "supported": supported,
            "message": msg,
            "rules": [r.model_dump() for r in rules],
        }

    def rescue_import_native_rules(self, selected_rules: list[RescuedOutlookRule]) -> dict[str, Any]:
        doc = self.personal_doc
        imported_count = 0
        for r in selected_rules:
            folder_path = normalize_folder_path(r.suggested_folder_path or r.name)
            if not folder_path:
                continue
            node = ensure_tree_path(doc.tree, folder_path)
            existing_keys = {canonical_rule_key(x) for x in node.rules}
            for sender in r.senders:
                entry = parse_rule_entry(sender)
                if canonical_rule_key(entry) not in existing_keys:
                    node.rules.append(entry)
                    existing_keys.add(canonical_rule_key(entry))
                    imported_count += 1
            for term in r.subject_terms:
                entry = parse_rule_entry({"label": f"{r.name}: {term}", "subject": term})
                if canonical_rule_key(entry) not in existing_keys:
                    node.rules.append(entry)
                    existing_keys.add(canonical_rule_key(entry))
                    imported_count += 1
        self.save_personal_doc(doc)
        return {
            "imported_rules": imported_count,
            "message": f"Restored {imported_count} condition(s) from legacy Outlook rules into YAML tree.",
        }

    def sync_native_rules(self, dry_run: bool = True) -> dict[str, Any]:
        eff_doc, _ = self.effective_doc()
        conn = self.get_connector()
        return conn.sync_native_rules(
            eff_doc,
            target_store_name=self.active_store_name(),
            root_subfolder=self.active_root_subfolder(),
            dry_run=dry_run,
            me_email=self.storage_config.me,
        )

    def ingest_uploaded_mail(self, filename: str, raw_bytes: bytes) -> MailMessage:
        conn = self.get_connector()
        mail = conn.ingest_mail_file(filename, raw_bytes)
        self._dropped_mail_cache[mail.entry_id] = mail
        if isinstance(conn, SandboxConnector):
            conn.add_dropped_mail(mail)
        return mail

    def close(self) -> None:
        if self._outlook is not None:
            self._outlook.close()
