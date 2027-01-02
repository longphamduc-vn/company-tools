"""Conflict, shadow, broad-rule, and Outlook Native Rules compatibility analyzer."""

from __future__ import annotations

from typing import Any

from .inference import PUBLIC_DOMAINS
from .models import CompiledNativeRule, ConditionAtom, ConflictItem, DryRunReport, NativeCompatItem, RuleEntry, RulesDocument, TreeNode
from .rule_engine import ordered_evaluation_nodes
from .yaml_store import canonical_rule_key, iter_tree, rule_display_label


def detect_conflicts(doc: RulesDocument, dry_run: DryRunReport | None = None) -> list[ConflictItem]:
    """Detect duplicate rules across folders, broad public domains, shadowed rules, and competing matches."""
    conflicts: list[ConflictItem] = []

    # 1. Duplicate canonical rules in different folders
    by_key: dict[str, list[tuple[str, str]]] = {}
    for fpath, node, _, _ in iter_tree(doc.tree):
        if not node.enabled:
            continue
        for r in node.rules:
            if not r.enabled:
                continue
            rkey = canonical_rule_key(r)
            by_key.setdefault(rkey, []).append((fpath, rule_display_label(r)))

            # Broad public domain check
            for atom in [*r.all, *r.any]:
                if atom.field == "from_domain" and isinstance(atom.value, str):
                    dom = atom.value.lower() if atom.value.startswith("@") else f"@{atom.value.lower()}"
                    if dom in PUBLIC_DOMAINS:
                        conflicts.append(
                            ConflictItem(
                                severity="warning",
                                kind="broad_rule",
                                message=f"Rule '{rule_display_label(r)}' in '{fpath}' matches public domain '{dom}'.",
                                folder_paths=[fpath],
                                rule_labels=[rule_display_label(r)],
                            )
                        )

    for rkey, occurrences in by_key.items():
        distinct_folders = sorted({f for f, _ in occurrences})
        if len(distinct_folders) > 1:
            label = occurrences[0][1]
            conflicts.append(
                ConflictItem(
                    severity="error",
                    kind="duplicate_rule",
                    message=(
                        f"Condition '{label}' is duplicated across {len(distinct_folders)} folders: "
                        f"{', '.join(distinct_folders)}."
                    ),
                    folder_paths=distinct_folders,
                    rule_labels=[label],
                )
            )

    # 2. Static shadow check: domain rule at higher priority shadowing exact sender rule at lower priority
    eval_nodes = ordered_evaluation_nodes(doc)
    seen_domains: list[tuple[str, str, str]] = []  # (domain, folder_path, label)
    for fpath, _, node, _, _, _ in eval_nodes:
        for r in node.rules:
            if not r.enabled or r.except_any:
                continue
            if len(r.all) == 1 and not r.any:
                atom = r.all[0]
                if atom.field == "from" and atom.op == "equals" and "@" in str(atom.value):
                    sender_dom = "@" + str(atom.value).lower().rsplit("@", 1)[1]
                    for dom, dom_folder, dom_label in seen_domains:
                        if dom == sender_dom and dom_folder != fpath:
                            conflicts.append(
                                ConflictItem(
                                    severity="warning",
                                    kind="shadowed_rule",
                                    message=(
                                        f"Rule '{rule_display_label(r)}' ({fpath}) may be shadowed by "
                                        f"broader rule '{dom_label}' ({dom_folder}) with higher priority."
                                    ),
                                    folder_paths=[dom_folder, fpath],
                                    rule_labels=[dom_label, rule_display_label(r)],
                                )
                            )
                elif atom.field == "from_domain" and atom.op == "equals" and node.actions.stop_processing:
                    dom = str(atom.value).lower()
                    if not dom.startswith("@"):
                        dom = "@" + dom
                    seen_domains.append((dom, fpath, rule_display_label(r)))

    # 3. Dynamic competing match conflicts from Dry-Run
    if dry_run is not None:
        pair_counts: dict[tuple[str, str], int] = {}
        for item in dry_run.items:
            if item.matched and item.primary_hit and item.competing_hits:
                for comp in item.competing_hits:
                    pair = (item.primary_hit.folder_path, comp.folder_path)
                    if pair[0] != pair[1]:
                        pair_counts[pair] = pair_counts.get(pair, 0) + 1
        for (winner, loser), cnt in pair_counts.items():
            conflicts.append(
                ConflictItem(
                    severity="info",
                    kind="competing_match",
                    message=(
                        f"{cnt} email(s) match both '{winner}' and '{loser}' "
                        f"(currently routed to '{winner}')."
                    ),
                    folder_paths=[winner, loser],
                )
            )

    return conflicts


_NATIVE_GROUPS = {
    "from": "sender",
    "from_domain": "sender",
    "subject": "subject",
    "body": "body",
    "to_cc": "recipient",
    "has_attachment": "attachment",
}


def check_rule_native_compatibility(
    entry: RuleEntry,
    inherit_parent: bool = False,
    variables: dict[str, Any] | None = None,
    me_email: str = "",
) -> tuple[bool, str]:
    """Check whether a RuleEntry keeps its meaning as an Outlook Native Rule.

    Outlook ORs the values inside one condition and ANDs different conditions. Anything that does
    not fit that shape must stay on the Local Rule Runner, otherwise it would catch unrelated mail.
    """
    if inherit_parent:
        return False, "Uses _inherit_parent (Local Rule Runner only)."
    if entry.except_any:
        return False, "Uses complex exception criteria (Local Rule Runner only)."
    if entry.all and entry.any:
        return False, "Combines both ALL and ANY groups (Local Rule Runner only)."

    atoms = entry.all or entry.any
    if not atoms:
        return False, "Empty rule."

    for atom in atoms:
        if atom.op == "regex":
            return False, "Outlook Native Rules do not support regex."
        if atom.field not in _NATIVE_GROUPS:
            return False, f"Outlook Native Rules do not support field '{atom.field}'."
        if atom.case_sensitive:
            return False, "Outlook Native Rules are case-insensitive."
        if atom.field == "has_attachment":
            if not atom.value:
                return False, "Outlook Native Rules cannot express 'has no attachment'."
            continue
        allowed_ops = {"in", "in_var", "equals"} if atom.field == "from_domain" else {"in", "in_var", "contains"}
        if atom.field == "from":
            allowed_ops = allowed_ops | {"equals"}
        if atom.op not in allowed_ops:
            return False, f"Outlook Native Rules do not support '{atom.op}' on '{atom.field}'."
        if atom.op == "in_var" and variables is None:
            continue
        values = _expand_atom_values(atom.value, atom.op, variables or {}, me_email)
        if not values:
            return False, "Condition has no value (empty or undefined variable)."
        if any("{{ME}}" in v for v in values):
            return False, "{{ME}} is not configured."
        if atom.field == "from" and any("@" not in v for v in values):
            return False, "Outlook Native Rules match sender addresses, not display names."

    groups = [_NATIVE_GROUPS[a.field] for a in atoms]
    if entry.any and len(set(groups)) > 1:
        return False, "ANY across different fields would become AND in Outlook."
    if entry.all and len(set(groups)) < len(groups):
        return False, "ALL on the same field would become OR in Outlook."

    return True, "Compatible with Outlook Native Rules (if account supports GetRules)."


def _check_node_rule(entry: RuleEntry, node: TreeNode, variables: dict[str, Any], me_email: str) -> tuple[bool, str]:
    if node.actions.copy_instead:
        return False, "copy_instead runs via Local Rule Runner."
    if node.actions.flag or node.actions.category:
        return False, "Flag/Category actions run via Local Rule Runner."
    return check_rule_native_compatibility(entry, node.inherit_parent, variables, me_email)


def analyze_native_compatibility(doc: RulesDocument, me_email: str = "") -> list[NativeCompatItem]:
    report: list[NativeCompatItem] = []
    for fpath, node, _, _ in iter_tree(doc.tree):
        for r in node.rules:
            ok, reason = _check_node_rule(r, node, doc.variables, me_email)
            report.append(
                NativeCompatItem(
                    folder_path=fpath,
                    rule_id=r.id,
                    rule_label=rule_display_label(r),
                    compatible=ok,
                    reason=reason,
                )
            )
    return report


def _expand_atom_values(val: Any, op: str, variables: dict[str, Any], me_email: str = "") -> list[str]:
    if op == "in_var":
        raw = variables.get(str(val), [])
        items = raw if isinstance(raw, list) else [raw]
    elif isinstance(val, list):
        items = val
    else:
        items = [val]
    out: list[str] = []
    for item in items:
        s = str(item or "").strip()
        if "{{ME}}" in s and me_email:
            s = s.replace("{{ME}}", me_email)
        if s:
            out.append(s)
    return out


def _sender_values(atom: ConditionAtom, variables: dict[str, Any], me_email: str) -> list[str]:
    values = _expand_atom_values(atom.value, atom.op, variables, me_email)
    if atom.field == "from_domain":
        return [v if v.startswith("@") else f"@{v}" for v in values]
    return values


def _dedupe_preserve(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for x in items:
        k = x.lower()
        if k not in seen:
            seen.add(k)
            out.append(x)
    return out


def compile_native_rules_plan(
    doc: RulesDocument,
    me_email: str = "",
    prefix: str = "[MRS:",
) -> dict[str, Any]:
    """Consolidate compatible conditions inside each folder into minimal Outlook Native Rules.

    Within one folder:
      - All sender/domain-only conditions merge into 1 Outlook rule (SenderAddress OR list).
      - All subject-only conditions merge into 1 Outlook rule (Subject OR list).
      - All body-only conditions merge into 1 Outlook rule (Body OR list).
      - All recipient-only conditions merge into 1 Outlook rule (RecipientAddress OR list).
      - Multi-field combined conditions (e.g. From AND Subject) compile individually to preserve AND semantics.
    """
    compiled: list[CompiledNativeRule] = []
    runner_only: list[NativeCompatItem] = []
    per_folder: dict[str, dict[str, Any]] = {}
    preempted: list[str] = []

    # Same order as the Local Rule Runner (priority, then deepest-first): the first rule wins
    for fpath, target_path, node, _, _, _ in ordered_evaluation_nodes(doc):
        earlier_runner_only = bool(runner_only)

        # Buckets for OR-mergeable pure conditions
        sender_vals: list[str] = []
        sender_ids: list[str] = []
        sender_labels: list[str] = []

        subject_vals: list[str] = []
        subject_ids: list[str] = []
        subject_labels: list[str] = []

        body_vals: list[str] = []
        body_ids: list[str] = []
        body_labels: list[str] = []

        recip_vals: list[str] = []
        recip_ids: list[str] = []
        recip_labels: list[str] = []

        combined_entries: list[CompiledNativeRule] = []
        folder_runner_count = 0
        folder_compat_count = 0

        for entry in node.rules:
            if not entry.enabled:
                continue
            ok, reason = _check_node_rule(entry, node, doc.variables, me_email)
            lbl = rule_display_label(entry)
            if not ok:
                folder_runner_count += 1
                runner_only.append(
                    NativeCompatItem(
                        folder_path=fpath,
                        rule_id=entry.id,
                        rule_label=lbl,
                        compatible=False,
                        reason=reason,
                    )
                )
                continue

            atoms = entry.all or entry.any
            fields = {a.field for a in atoms}

            # Pure sender/domain (can safely merge into 1 OR SenderAddress list)
            if fields <= {"from", "from_domain"} and (len(atoms) == 1 or bool(entry.any)):
                for a in atoms:
                    sender_vals.extend(_sender_values(a, doc.variables, me_email))
                sender_ids.append(entry.id)
                sender_labels.append(lbl)
                folder_compat_count += 1
            elif fields == {"subject"} and (len(atoms) == 1 or bool(entry.any)):
                for a in atoms:
                    subject_vals.extend(_expand_atom_values(a.value, a.op, doc.variables, me_email))
                subject_ids.append(entry.id)
                subject_labels.append(lbl)
                folder_compat_count += 1
            elif fields == {"body"} and (len(atoms) == 1 or bool(entry.any)):
                for a in atoms:
                    body_vals.extend(_expand_atom_values(a.value, a.op, doc.variables, me_email))
                body_ids.append(entry.id)
                body_labels.append(lbl)
                folder_compat_count += 1
            elif fields <= {"to", "cc", "to_cc"} and (len(atoms) == 1 or bool(entry.any)):
                for a in atoms:
                    recip_vals.extend(_expand_atom_values(a.value, a.op, doc.variables, me_email))
                recip_ids.append(entry.id)
                recip_labels.append(lbl)
                folder_compat_count += 1
            else:
                # Combined AND rule (e.g. From + Subject + HasAttachment)
                c_senders: list[str] = []
                c_subj: list[str] = []
                c_body: list[str] = []
                c_recip: list[str] = []
                c_att = False
                for a in atoms:
                    if a.field in ("from", "from_domain"):
                        c_senders.extend(_sender_values(a, doc.variables, me_email))
                    elif a.field == "subject":
                        c_subj.extend(_expand_atom_values(a.value, a.op, doc.variables, me_email))
                    elif a.field == "body":
                        c_body.extend(_expand_atom_values(a.value, a.op, doc.variables, me_email))
                    elif a.field in ("to", "cc", "to_cc"):
                        c_recip.extend(_expand_atom_values(a.value, a.op, doc.variables, me_email))
                    elif a.field == "has_attachment" and bool(a.value):
                        c_att = True
                combined_entries.append(
                    CompiledNativeRule(
                        rule_name=f"{prefix}{fpath}] {lbl}"[:120],
                        folder_path=fpath,
                        target_folder_path=target_path,
                        kind="combined",
                        senders=_dedupe_preserve(c_senders),
                        subject_terms=_dedupe_preserve(c_subj),
                        body_terms=_dedupe_preserve(c_body),
                        recipient_addrs=_dedupe_preserve(c_recip),
                        has_attachment=c_att,
                        source_rule_ids=[entry.id],
                        source_labels=[lbl],
                        actions=node.actions.model_copy(deep=True),
                    )
                )
                folder_compat_count += 1

        folder_compiled: list[CompiledNativeRule] = []
        bucket_count = (
            int(bool(sender_vals))
            + int(bool(subject_vals))
            + int(bool(body_vals))
            + int(bool(recip_vals))
            + len(combined_entries)
        )

        if sender_vals:
            deduped = _dedupe_preserve(sender_vals)
            rname = f"{prefix}{fpath}]" if bucket_count == 1 else f"{prefix}{fpath}] Senders ({len(deduped)})"
            folder_compiled.append(
                CompiledNativeRule(
                    rule_name=rname[:120],
                    folder_path=fpath,
                    target_folder_path=target_path,
                    kind="senders",
                    senders=deduped,
                    source_rule_ids=sender_ids,
                    source_labels=sender_labels,
                    actions=node.actions.model_copy(deep=True),
                )
            )
        if subject_vals:
            deduped = _dedupe_preserve(subject_vals)
            rname = f"{prefix}{fpath}]" if bucket_count == 1 else f"{prefix}{fpath}] Subject ({len(deduped)})"
            folder_compiled.append(
                CompiledNativeRule(
                    rule_name=rname[:120],
                    folder_path=fpath,
                    target_folder_path=target_path,
                    kind="subject",
                    subject_terms=deduped,
                    source_rule_ids=subject_ids,
                    source_labels=subject_labels,
                    actions=node.actions.model_copy(deep=True),
                )
            )
        if body_vals:
            deduped = _dedupe_preserve(body_vals)
            rname = f"{prefix}{fpath}]" if bucket_count == 1 else f"{prefix}{fpath}] Body ({len(deduped)})"
            folder_compiled.append(
                CompiledNativeRule(
                    rule_name=rname[:120],
                    folder_path=fpath,
                    target_folder_path=target_path,
                    kind="body",
                    body_terms=deduped,
                    source_rule_ids=body_ids,
                    source_labels=body_labels,
                    actions=node.actions.model_copy(deep=True),
                )
            )
        if recip_vals:
            deduped = _dedupe_preserve(recip_vals)
            rname = f"{prefix}{fpath}]" if bucket_count == 1 else f"{prefix}{fpath}] Recipients ({len(deduped)})"
            folder_compiled.append(
                CompiledNativeRule(
                    rule_name=rname[:120],
                    folder_path=fpath,
                    target_folder_path=target_path,
                    kind="recipients",
                    recipient_addrs=deduped,
                    source_rule_ids=recip_ids,
                    source_labels=recip_labels,
                    actions=node.actions.model_copy(deep=True),
                )
            )
        folder_compiled.extend(combined_entries)

        compiled.extend(folder_compiled)
        if earlier_runner_only and folder_compiled:
            preempted.append(fpath)
        per_folder[fpath] = {
            "native_rule_count": len(folder_compiled),
            "consolidated_conditions": folder_compat_count,
            "runner_only_count": folder_runner_count,
            "compiled_names": [c.rule_name for c in folder_compiled],
        }

    return {
        "compiled_rules": [c.model_dump() for c in compiled],
        "runner_only_rules": [r.model_dump() for r in runner_only],
        "per_folder": per_folder,
        "precedence_warning": (
            "Outlook applies native rules before the Local Runner, so these folders may receive mail meant for "
            f"higher-priority runner-only rules: {', '.join(preempted)}."
            if preempted
            else ""
        ),
        "native_rule_count": len(compiled),
        "consolidated_conditions": sum(v["consolidated_conditions"] for v in per_folder.values()),
        "runner_only_count": len(runner_only),
    }
