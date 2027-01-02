"""Deepest-first Tree-as-Rule evaluator and Dry-Run simulator."""

from __future__ import annotations

import re
from typing import Any

from .models import (
    ConditionAtom,
    DryRunReport,
    MailDryRunItem,
    MailMessage,
    MatchHit,
    RuleEntry,
    RulesDocument,
    TreeNode,
)
from .yaml_store import iter_tree, rule_display_label

# Fields the fast Outlook table reader cannot provide (To/CC only carry display names there).
DETAIL_FIELDS = {"body", "attachment_ext", "header", "to", "cc", "to_cc"}


def _extract_domain(email_addr: str) -> str:
    addr = (email_addr or "").strip().lower()
    if "@" not in addr:
        return ""
    return "@" + addr.rsplit("@", 1)[1]


def _substitute_placeholders(val: Any, me_email: str) -> Any:
    if isinstance(val, str):
        if "{{ME}}" in val and me_email:
            return val.replace("{{ME}}", me_email)
        return val
    if isinstance(val, list):
        return [_substitute_placeholders(x, me_email) for x in val]
    return val


def _compare_text(actual: str, expected: str, op: str, case_sensitive: bool) -> bool:
    a = actual if case_sensitive else actual.lower()
    e = expected if case_sensitive else expected.lower()
    if op == "equals":
        return a.strip() == e.strip()
    if op == "contains":
        return e in a
    if op == "starts_with":
        return a.startswith(e)
    if op == "ends_with":
        return a.endswith(e)
    if op == "regex":
        flags = 0 if case_sensitive else re.IGNORECASE
        try:
            return re.search(expected, actual, flags) is not None
        except re.error:
            return False
    return False


def evaluate_atom(
    atom: ConditionAtom,
    mail: MailMessage,
    variables: dict[str, Any],
    me_email: str = "",
) -> bool:
    """Evaluate one ConditionAtom against a MailMessage."""
    expected = _substitute_placeholders(atom.value, me_email)
    op = atom.op

    if op == "in_var":
        var_val = variables.get(str(expected), [])
        if isinstance(var_val, list):
            candidates = [_substitute_placeholders(v, me_email) for v in var_val]
        else:
            candidates = [_substitute_placeholders(var_val, me_email)]
        op = "in"
        expected = candidates

    field = atom.field
    if field == "has_attachment":
        return bool(mail.has_attachment) == bool(expected)

    if field == "attachment_ext":
        mail_exts = {
            ("." + fname.rsplit(".", 1)[1].lower())
            for fname in mail.attachments
            if "." in fname
        }
        if not mail_exts:
            return False
        want = expected if isinstance(expected, list) else [expected]
        want_norm = {str(w).lower() if str(w).startswith(".") else f".{str(w).lower()}" for w in want}
        return bool(mail_exts & want_norm)

    # Extract actual string(s) for the target field
    if field == "from":
        actuals = [mail.sender_email or "", mail.sender_name or ""]
    elif field == "from_domain":
        actuals = [_extract_domain(mail.sender_email)]
    elif field == "to":
        actuals = list(mail.to)
    elif field == "cc":
        actuals = list(mail.cc)
    elif field == "to_cc":
        actuals = [*mail.to, *mail.cc]
    elif field == "subject":
        actuals = [mail.subject or ""]
    elif field == "body":
        actuals = [mail.body_text or mail.body_preview or ""]
    elif field == "header":
        if atom.header_name:
            h_val = next(
                (v for k, v in mail.headers.items() if k.lower() == atom.header_name.lower()),
                "",
            )
            actuals = [h_val]
        else:
            actuals = [f"{k}: {v}" for k, v in mail.headers.items()]
    else:
        return False

    if op == "in":
        items = expected if isinstance(expected, list) else [expected]
        for item in items:
            item_str = str(item)
            inner_op = "equals" if field in ("from", "from_domain") and ("@" in item_str) else "contains"
            if field == "from_domain" and not item_str.startswith("@"):
                item_str = "@" + item_str
            if any(_compare_text(act, item_str, inner_op, atom.case_sensitive) for act in actuals if act):
                return True
        return False

    expected_str = str(expected)
    if field == "from_domain" and op == "equals" and expected_str and not expected_str.startswith("@"):
        expected_str = "@" + expected_str

    return any(_compare_text(act, expected_str, op, atom.case_sensitive) for act in actuals if act)


def _uses_details(entry: RuleEntry) -> bool:
    return any(a.field in DETAIL_FIELDS for a in [*entry.all, *entry.any, *entry.except_any])


def entry_needs_details(entry: RuleEntry, mail: MailMessage, variables: dict[str, Any], me_email: str = "") -> bool:
    """True when `entry` can only be decided after loading the full mail (cheap conditions are checked first)."""
    if mail.details_loaded or not entry.enabled or not _uses_details(entry):
        return False

    def _passes(atom: ConditionAtom) -> bool:
        return evaluate_atom(atom, mail, variables, me_email)

    if any(a.field not in DETAIL_FIELDS and not _passes(a) for a in entry.all):
        return False
    if entry.any and not any(a.field in DETAIL_FIELDS or _passes(a) for a in entry.any):
        return False
    return not any(a.field not in DETAIL_FIELDS and _passes(a) for a in entry.except_any)


def mail_needs_details(doc: RulesDocument, mail: MailMessage, me_email: str = "") -> bool:
    return not mail.details_loaded and any(
        entry_needs_details(entry, mail, doc.variables, me_email)
        for _, _, node, _, _, _ in ordered_evaluation_nodes(doc)
        for entry in node.rules
    )


def evaluate_rule_entry(
    entry: RuleEntry,
    mail: MailMessage,
    variables: dict[str, Any],
    me_email: str = "",
) -> bool:
    """Evaluate a single RuleEntry against a MailMessage."""
    if not entry.enabled:
        return False
    if not entry.all and not entry.any:
        return False
    if not mail.details_loaded and _uses_details(entry):
        # Unknown is not "no": an `except: body` rule must not fire on a mail whose body was never read.
        return False
    if entry.all and not all(evaluate_atom(a, mail, variables, me_email) for a in entry.all):
        return False
    if entry.any and not any(evaluate_atom(a, mail, variables, me_email) for a in entry.any):
        return False
    if entry.except_any and any(evaluate_atom(a, mail, variables, me_email) for a in entry.except_any):
        return False
    return True


def _node_matches(
    node: TreeNode,
    mail: MailMessage,
    variables: dict[str, Any],
    me_email: str,
) -> RuleEntry | None:
    if not node.enabled or not node.rules:
        return None
    for entry in node.rules:
        if evaluate_rule_entry(entry, mail, variables, me_email):
            return entry
    return None


def ordered_evaluation_nodes(doc: RulesDocument) -> list[tuple[str, str, TreeNode, int, list[TreeNode], int]]:
    """Return active tree nodes sorted by (priority_or_100, -depth, tree_order)."""
    rows: list[tuple[str, str, TreeNode, int, list[TreeNode], int]] = []
    for idx, (folder_path, node, depth, parents) in enumerate(iter_tree(doc.tree)):
        if not node.enabled:
            continue
        # If any ancestor is disabled, skip subtree
        if any(not p.enabled for p in parents):
            continue
        if not node.rules:
            continue
        target_path = node.remapped_folder or folder_path
        rows.append((folder_path, target_path, node, depth, parents, idx))

    rows.sort(key=lambda r: (r[2].priority if r[2].priority is not None else 100, -r[3], r[5]))
    return rows


def match_mail(
    doc: RulesDocument,
    mail: MailMessage,
    me_email: str = "",
) -> list[MatchHit]:
    """Return all matching folder hits in evaluation priority order."""
    hits: list[MatchHit] = []
    for folder_path, target_path, node, depth, parents, _ in ordered_evaluation_nodes(doc):
        # Honor `_inherit_parent: true`
        if node.inherit_parent and parents:
            parent_node = parents[-1]
            if parent_node.rules and _node_matches(parent_node, mail, doc.variables, me_email) is None:
                continue

        matched_entry = _node_matches(node, mail, doc.variables, me_email)
        if matched_entry is not None:
            hits.append(
                MatchHit(
                    folder_path=folder_path,
                    target_folder_path=target_path,
                    rule_id=matched_entry.id,
                    rule_label=rule_display_label(matched_entry),
                    priority=node.priority if node.priority is not None else 100,
                    depth=depth,
                    actions=node.actions.model_copy(deep=True),
                )
            )
    return hits


def run_dry_run(
    doc: RulesDocument,
    mails: list[MailMessage],
    active_store_name: str = "",
    me_email: str = "",
) -> DryRunReport:
    """Evaluate all mails safely without modifying Outlook or any PST store."""
    items: list[MailDryRunItem] = []
    folder_counts: dict[str, int] = {}
    matched_count = 0
    competing_count = 0

    for mail in mails:
        hits = match_mail(doc, mail, me_email=me_email)
        if hits:
            matched_count += 1
            primary = hits[0]
            competing = hits[1:]
            if competing:
                competing_count += 1
            folder_counts[primary.target_folder_path] = folder_counts.get(primary.target_folder_path, 0) + 1
            items.append(
                MailDryRunItem(
                    entry_id=mail.entry_id,
                    subject=mail.subject,
                    sender_email=mail.sender_email,
                    sender_name=mail.sender_name,
                    received_at=mail.received_at,
                    source_folder=mail.folder_path,
                    matched=True,
                    primary_hit=primary,
                    competing_hits=competing,
                )
            )
        else:
            items.append(
                MailDryRunItem(
                    entry_id=mail.entry_id,
                    subject=mail.subject,
                    sender_email=mail.sender_email,
                    sender_name=mail.sender_name,
                    received_at=mail.received_at,
                    source_folder=mail.folder_path,
                    matched=False,
                )
            )

    return DryRunReport(
        active_store=active_store_name,
        total_mails=len(mails),
        matched_count=matched_count,
        unmatched_count=len(mails) - matched_count,
        competing_count=competing_count,
        folder_counts=folder_counts,
        items=items,
    )
