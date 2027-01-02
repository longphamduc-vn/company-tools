"""Pydantic models for Mail Rule Studio (Tree-as-Rule, Store Lifecycle, Execution)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Optional
from pydantic import BaseModel, Field


ConditionField = Literal[
    "from",
    "from_domain",
    "to",
    "cc",
    "to_cc",
    "subject",
    "body",
    "has_attachment",
    "attachment_ext",
    "header",
]

ConditionOp = Literal[
    "equals",
    "contains",
    "starts_with",
    "ends_with",
    "regex",
    "in",
    "in_var",
    "bool",
]


class ConditionAtom(BaseModel):
    """Single atomic predicate evaluated against a MailMessage."""

    field: ConditionField
    op: ConditionOp = "equals"
    value: Any = ""
    case_sensitive: bool = False
    header_name: Optional[str] = None


class RuleEntry(BaseModel):
    """Single rule entry inside a folder node's `_rule` list.

    A node matches if ANY enabled RuleEntry in its `rules` list matches.
    Inside one RuleEntry:
      - all conditions in `all` must pass (if non-empty)
      - at least one condition in `any` must pass (if non-empty)
      - none of the conditions in `except_any` may pass
    """

    id: str = ""
    label: Optional[str] = None
    enabled: bool = True
    all: list[ConditionAtom] = Field(default_factory=list)
    any: list[ConditionAtom] = Field(default_factory=list)
    except_any: list[ConditionAtom] = Field(default_factory=list)
    raw_shorthand: Optional[str] = None
    # Original YAML of a rule that failed validation: kept verbatim, never evaluated.
    invalid_raw: Any = None
    source_layer: Literal["personal", "team", "team_override"] = "personal"


class ActionConfig(BaseModel):
    """Actions taken when an email matches a folder node."""

    move_to_folder: bool = True
    copy_instead: bool = False
    mark_read: bool = False
    flag: bool = False
    category: Optional[str] = None
    stop_processing: bool = True


class TreeNode(BaseModel):
    """Recursive folder node: the folder tree IS the rule hierarchy."""

    name: str
    enabled: bool = True
    priority: Optional[int] = None
    inherit_parent: bool = False
    rules: list[RuleEntry] = Field(default_factory=list)
    actions: ActionConfig = Field(default_factory=ActionConfig)
    children: list["TreeNode"] = Field(default_factory=list)
    source_layer: Literal["personal", "team", "team_override"] = "personal"
    remapped_folder: Optional[str] = None


TreeNode.model_rebuild()


class TreeMetadata(BaseModel):
    name: str = "Mail Rule Studio Workspace"
    description: str = ""
    author: str = ""
    version: str = "1.0.0"
    updated_at: str = Field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))


class TeamSource(BaseModel):
    name: str
    path: str
    enabled: bool = True
    auto_reload: bool = True


class BranchOverride(BaseModel):
    enabled: Optional[bool] = None
    remap_folder: Optional[str] = None
    priority: Optional[int] = None
    inherit_parent: Optional[bool] = None
    actions: Optional[ActionConfig] = None
    add_rules: list[RuleEntry] = Field(default_factory=list)
    remove_rules: list[str] = Field(default_factory=list)


class RulesDocument(BaseModel):
    """Complete YAML rule document (either team-shared or personal)."""

    schema_version: int = 1
    metadata: TreeMetadata = Field(default_factory=TreeMetadata)
    variables: dict[str, Any] = Field(default_factory=dict)
    team_sources: list[TeamSource] = Field(default_factory=list)
    overrides: dict[str, BranchOverride] = Field(default_factory=dict)
    tree: list[TreeNode] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Local Storage & PST Store Lifecycle Models (never shared in team YAML)
# ---------------------------------------------------------------------------

class SourceFolderConfig(BaseModel):
    store: str = ""
    path: str = "Inbox"


class StoreRef(BaseModel):
    name: str
    path: str
    root_subfolder: str = ""
    status: Literal["active", "archived", "corrupted_replaced"] = "active"
    created_at: str = Field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    notes: str = ""


class StorePolicy(BaseModel):
    base_dir: str = ""
    naming_pattern: str = "Mail_{year}_{seq:02d}.pst"
    display_pattern: str = "Mail_{year}_{seq:02d}"
    rotate_yearly: bool = True
    auto_attach_pst: bool = True
    # Create this year's PST when no PST is the target yet
    auto_create_pst: bool = True
    max_size_gb: float = 15.0
    warn_ratio: float = 0.85
    active_store: Optional[StoreRef] = None


class StorageLocalConfig(BaseModel):
    schema_version: int = 1
    connector: Literal["sandbox", "outlook_com"] = "sandbox"
    me: str = ""
    inbox_limit: int = 100
    source_folders: list[SourceFolderConfig] = Field(default_factory=list)
    store_policy: StorePolicy = Field(default_factory=StorePolicy)
    archive_stores: list[StoreRef] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Runtime Mail, Store Health, Dry-Run, Execution, Conflict, Diff, Rescue
# ---------------------------------------------------------------------------

class MailMessage(BaseModel):
    entry_id: str
    store_id: str = ""
    store_name: str = ""
    folder_path: str = "Inbox"
    subject: str = ""
    sender_name: str = ""
    sender_email: str = ""
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    received_at: str = ""
    sent_at: str = ""
    body_preview: str = ""
    has_attachment: bool = False
    attachments: list[str] = Field(default_factory=list)
    is_read: bool = False
    categories: list[str] = Field(default_factory=list)
    headers: dict[str, str] = Field(default_factory=dict)
    # Full body used for matching only; never sent to the UI.
    body_text: str = Field(default="", exclude=True)
    # False when the fast inbox reader skipped body, recipients, attachment names and headers.
    details_loaded: bool = True


@dataclass(slots=True)
class MailHeader:
    """One mail as seen by the year scan. A plain dataclass: a scan keeps many thousands of them in memory."""

    entry_id: str
    store_id: str = ""
    store_name: str = ""
    folder_path: str = ""
    subject: str = ""
    sender_email: str = ""
    sent_at: str = ""
    received_at: str = ""
    size_bytes: int = 0
    message_id: str = ""
    sender_name: str = ""
    has_attachment: bool = False
    # Path to use in another store; differs from folder_path only for an inbox with a localised name
    archive_path: str = ""

    def to_mail(self) -> MailMessage:
        """Without body, recipients and headers, which a scan does not read."""
        return MailMessage(
            entry_id=self.entry_id,
            store_id=self.store_id,
            store_name=self.store_name,
            folder_path=self.folder_path,
            subject=self.subject,
            sender_name=self.sender_name,
            sender_email=self.sender_email,
            sent_at=self.sent_at,
            received_at=self.received_at,
            has_attachment=self.has_attachment,
            details_loaded=False,
        )


@dataclass
class FolderStat:
    """A folder and what is directly in it, subfolders not included."""

    path: str
    entry_id: str = ""
    # Why the folder must stay, "" when it is an ordinary mail folder
    protected: str = ""
    items: int = 0
    size_bytes: int = 0
    oldest: str = ""
    newest: str = ""
    error: str = ""


class MailAttachmentInfo(BaseModel):
    name: str
    size_bytes: int = 0


class MailDetail(BaseModel):
    entry_id: str
    store_id: str = ""
    store_name: str = ""
    folder_path: str = "Inbox"
    subject: str = ""
    sender_name: str = ""
    sender_email: str = ""
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    received_at: str = ""
    body_text: str = ""
    body_html: str = ""
    has_attachment: bool = False
    attachments: list[MailAttachmentInfo] = Field(default_factory=list)
    is_read: bool = False
    categories: list[str] = Field(default_factory=list)


class StoreHealthInfo(BaseModel):
    name: str
    store_id: str = ""
    file_path: str = ""
    store_type: str = "pst"
    size_bytes: int = 0
    size_gb: float = 0.0
    max_size_gb: float = 15.0
    usage_pct: float = 0.0
    status: Literal["ok", "warning_size", "over_limit", "error", "unmounted"] = "ok"
    is_active: bool = False
    is_default: bool = False
    error_message: Optional[str] = None
    scanpst_hint: Optional[str] = None


class MatchHit(BaseModel):
    folder_path: str
    target_folder_path: str
    rule_id: str
    rule_label: str
    priority: int
    depth: int
    actions: ActionConfig


class MailDryRunItem(BaseModel):
    entry_id: str
    subject: str
    sender_email: str
    sender_name: str
    received_at: str
    source_folder: str
    matched: bool
    primary_hit: Optional[MatchHit] = None
    competing_hits: list[MatchHit] = Field(default_factory=list)


class DryRunReport(BaseModel):
    active_store: str
    total_mails: int
    matched_count: int
    unmatched_count: int
    competing_count: int
    folder_counts: dict[str, int] = Field(default_factory=dict)
    items: list[MailDryRunItem] = Field(default_factory=list)


class ExecutionMoveRecord(BaseModel):
    id: Optional[int] = None
    run_id: str
    old_entry_id: str
    old_store_id: str = ""
    old_folder_path: str
    new_entry_id: str
    new_store_id: str = ""
    new_folder_path: str
    subject: str = ""
    sender_email: str = ""
    matched_folder: str = ""
    matched_rule_label: str = ""
    action_summary: str = ""
    operation: Literal["move", "copy", "in_place"] = "move"
    undone: bool = False


class ExecutionRunSummary(BaseModel):
    run_id: str
    timestamp: str
    connector: str
    source_folder: str
    active_store: str
    total_scanned: int
    total_moved: int
    total_errors: int = 0
    status: str = "completed"
    undone_at: Optional[str] = None
    errors: list[str] = Field(default_factory=list)
    records: list[ExecutionMoveRecord] = Field(default_factory=list)


class ConflictItem(BaseModel):
    severity: Literal["error", "warning", "info"] = "warning"
    kind: Literal["duplicate_rule", "shadowed_rule", "broad_rule", "competing_match"]
    message: str
    folder_paths: list[str] = Field(default_factory=list)
    rule_labels: list[str] = Field(default_factory=list)


class SuggestedRuleOption(BaseModel):
    key: str
    title: str
    subtitle: str
    kind: Literal["add_rule", "create_subfolder"] = "add_rule"
    recommended: bool = False
    warning: Optional[str] = None
    match_count: int = 0
    subfolder_name: Optional[str] = None
    rules: list[RuleEntry] = Field(default_factory=list)


class BranchDiffItem(BaseModel):
    folder_path: str
    change_type: Literal["new_folder", "new_rule", "unchanged", "conflict"]
    rule_label: Optional[str] = None
    detail: str = ""


class ImportDiffReport(BaseModel):
    source_name: str
    mount_under: str = ""
    new_folders: list[str] = Field(default_factory=list)
    new_rules_count: int = 0
    unchanged_count: int = 0
    conflict_count: int = 0
    items: list[BranchDiffItem] = Field(default_factory=list)


class NativeCompatItem(BaseModel):
    folder_path: str
    rule_id: str
    rule_label: str
    compatible: bool
    reason: str = ""


class CompiledNativeRule(BaseModel):
    """One consolidated Outlook Native Rule (e.g. merges all senders in a folder into 1 rule)."""

    rule_name: str
    folder_path: str
    target_folder_path: str
    kind: Literal["senders", "subject", "body", "recipients", "combined"] = "senders"
    senders: list[str] = Field(default_factory=list)
    subject_terms: list[str] = Field(default_factory=list)
    body_terms: list[str] = Field(default_factory=list)
    recipient_addrs: list[str] = Field(default_factory=list)
    has_attachment: bool = False
    source_rule_ids: list[str] = Field(default_factory=list)
    source_labels: list[str] = Field(default_factory=list)
    actions: ActionConfig = Field(default_factory=ActionConfig)
