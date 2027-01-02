"""Conflict, shadow, broad-rule, and Outlook Native Rules compatibility analyzer."""

from __future__ import annotations

import hashlib
import json
import re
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


# Conditions the Outlook object model can create, in the order they are written.
# compiled key -> RuleConditions property
OUTLOOK_CONDITIONS = {
    "from": "From",
    "sender_address": "SenderAddress",
    "subject": "Subject",
    "body": "Body",
    "recipient_address": "RecipientAddress",
    "message_header": "MessageHeader",
}
MAX_RULE_NAME = 120
_FULL_ADDRESS = re.compile(r"^[^@\s<>;,]+@[^@\s<>;,]+$")
_BUCKET_KINDS = {
    "from": ("senders", "Senders"),
    "sender_address": ("senders", "Domains"),
    "subject": ("subject", "Subject"),
    "body": ("body", "Body"),
    "recipient_address": ("recipients", "Recipients"),
    "message_header": ("combined", "Header"),
    "has_attachment": ("combined", "Attachment"),
}


class _NotExpressible(Exception):
    """The YAML rule has no Outlook rule with the same meaning."""


def _atom_to_outlook(atom: ConditionAtom, variables: dict[str, Any], me_email: str) -> tuple[str, list[str]]:
    """Return (compiled condition key, values) or raise _NotExpressible."""
    if atom.op == "regex":
        raise _NotExpressible("Outlook rules do not support regular expressions.")
    if atom.field == "attachment_ext":
        raise _NotExpressible("Outlook rules cannot check attachment file types.")
    if atom.field == "has_attachment":
        if not atom.value:
            raise _NotExpressible("Outlook rules cannot check for 'no attachment'.")
        return "has_attachment", []
    if atom.field in ("to", "cc"):
        raise _NotExpressible(f"Outlook rules cannot check '{atom.field}' alone; use 'to_cc' (To or Cc).")
    if atom.field == "header" and atom.header_name:
        raise _NotExpressible(
            "Outlook rules search all message headers together and cannot check one named header; "
            f"use plain header text such as '{atom.header_name}: value'."
        )
    if atom.case_sensitive:
        raise _NotExpressible("Outlook rules ignore upper/lower case.")

    is_list = atom.op in ("in", "in_var")
    if isinstance(atom.value, list) and not is_list:
        raise _NotExpressible(f"'{atom.op}' needs a single value, not a list.")
    values = _expand_atom_values(atom.value, atom.op, variables, me_email)
    if not values:
        raise _NotExpressible("Condition has no value (empty or undefined variable).")
    if any(not v.strip() for v in values):
        raise _NotExpressible("Condition contains an empty value.")
    if any("{{ME}}" in v for v in values):
        raise _NotExpressible("{{ME}} is not configured.")

    if atom.field == "from":
        # Lists compare full addresses for equality, exactly like the rule engine does
        if atom.op == "equals" or (is_list and all("@" in v for v in values)):
            values = [v.strip() for v in values]
            if any(v.startswith("@") for v in values):
                raise _NotExpressible("'from' needs a full address; use 'from_domain' for a domain.")
            if any(not _FULL_ADDRESS.match(v) for v in values):
                raise _NotExpressible("Outlook rules match sender addresses, not display names.")
            return "from", values
        if any("@" not in v for v in values):
            raise _NotExpressible("Outlook rules match sender addresses, not display names.")
        if atom.op == "contains":
            return "sender_address", values
    elif atom.field == "from_domain":
        if atom.op == "equals" or is_list:
            return "sender_address", [v if v.startswith("@") else f"@{v}" for v in (x.strip() for x in values)]
        if atom.op == "contains" and all(v.startswith("@") for v in values):
            return "sender_address", values
    elif atom.op == "contains" or is_list:
        return {"to_cc": "recipient_address", "header": "message_header"}.get(atom.field, atom.field), values
    raise _NotExpressible(f"Outlook rules do not support '{atom.op}' on '{atom.field}'.")


def _add_condition(target: dict[str, list[str]], key: str, values: list[str]) -> None:
    target[key] = _dedupe_preserve([*target.get(key, []), *values])


def _compile_entry(
    entry: RuleEntry, variables: dict[str, Any], me_email: str
) -> tuple[list[dict[str, list[str]]], dict[str, list[str]]]:
    """Return (alternatives, exceptions). Every alternative becomes a rule or joins a merged one.

    Outlook ORs the values of one condition, ANDs different conditions, and blocks on any exception.
    An ANY group is therefore split into one alternative per Outlook condition.
    """
    if not entry.all and not entry.any:
        raise _NotExpressible("Empty rule.")

    required: dict[str, list[str]] = {}
    for atom in entry.all:
        key, values = _atom_to_outlook(atom, variables, me_email)
        if key in required and key != "has_attachment":
            raise _NotExpressible("ALL on the same field would become OR in Outlook.")
        required[key] = values

    optional: dict[str, list[str]] = {}
    for atom in entry.any:
        key, values = _atom_to_outlook(atom, variables, me_email)
        if key in required and key != "has_attachment":
            raise _NotExpressible("The same field in ALL and ANY would become OR in Outlook.")
        _add_condition(optional, key, values)

    exceptions: dict[str, list[str]] = {}
    for atom in entry.except_any:
        try:
            key, values = _atom_to_outlook(atom, variables, me_email)
        except _NotExpressible as exc:
            raise _NotExpressible(f"Exception: {exc}") from None
        _add_condition(exceptions, key, values)

    alternatives = [{**required, key: values} for key, values in optional.items()] or [required]
    return alternatives, exceptions


def check_rule_native_compatibility(
    entry: RuleEntry,
    inherit_parent: bool = False,
    variables: dict[str, Any] | None = None,
    me_email: str = "",
) -> tuple[bool, str]:
    """Check whether a RuleEntry keeps its meaning as Outlook rules."""
    if inherit_parent:
        return False, "Uses _inherit_parent; Outlook rules cannot depend on another rule."
    try:
        _compile_entry(entry, variables or {}, me_email)
    except _NotExpressible as exc:
        return False, str(exc)
    return True, "Can be created as an Outlook rule (if the account supports rules)."


def _check_node_rule(entry: RuleEntry, node: TreeNode, variables: dict[str, Any], me_email: str) -> tuple[bool, str]:
    actions = node.actions
    if entry.invalid_raw is not None:
        return False, "The rule is invalid in YAML."
    if actions.mark_read:
        return False, "Outlook does not let programs create rules that mark mail as read."
    if actions.copy_instead and (actions.flag or actions.category):
        return False, "Outlook would also flag/categorize the original mail, not only the copy."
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
    values = ["" if item is None else str(item) for item in items]
    return [v.replace("{{ME}}", me_email) if me_email else v for v in values]


def _dedupe_preserve(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for x in items:
        k = x.lower()
        if k not in seen:
            seen.add(k)
            out.append(x)
    return out


def _unique_rule_name(prefix: str, folder_path: str, suffix: str, used: set[str]) -> str:
    """Build '[MRS:folder] suffix' within Outlook's length limit, unique even after truncation."""
    suffix = " ".join(suffix.split())
    full = f"{prefix}{folder_path}]" + (f" {suffix}" if suffix else "")
    name = full
    if len(full) > MAX_RULE_NAME:
        tag = f"~{hashlib.sha1(full.encode('utf-8')).hexdigest()[:8]}"
        name = full[: MAX_RULE_NAME - len(tag)] + tag
    counter = 2
    unique = name
    while unique.lower() in used:
        tail = f" ({counter})"
        unique = name[: MAX_RULE_NAME - len(tail)] + tail
        counter += 1
    used.add(unique.lower())
    return unique


def _condition_block(values: dict[str, list[str]]) -> dict[str, Any]:
    block: dict[str, Any] = {key: list(values.get(key, [])) for key in OUTLOOK_CONDITIONS}
    block["has_attachment"] = "has_attachment" in values
    return block


def _build_compiled_rule(draft: dict[str, Any], name: str, folder_path: str, target_path: str, node: TreeNode) -> dict[str, Any]:
    conditions = _condition_block(draft["conditions"])
    actions = node.actions
    rule = CompiledNativeRule(
        rule_name=name,
        folder_path=folder_path,
        target_folder_path=target_path,
        kind=draft["kind"],
        senders=[*conditions["from"], *conditions["sender_address"]],
        subject_terms=conditions["subject"],
        body_terms=conditions["body"],
        recipient_addrs=conditions["recipient_address"],
        has_attachment=conditions["has_attachment"],
        source_rule_ids=draft["ids"],
        source_labels=draft["labels"],
        actions=actions.model_copy(deep=True),
    ).model_dump()
    rule["conditions"] = conditions
    rule["exceptions"] = _condition_block(draft["exceptions"])
    rule["outlook_actions"] = {
        "move_to_folder": actions.move_to_folder and not actions.copy_instead,
        "copy_to_folder": actions.copy_instead,
        "categories": [c.strip() for c in (actions.category or "").split(",") if c.strip()],
        "flag": actions.flag,
    }
    return rule


def compile_native_rules_plan(
    doc: RulesDocument,
    me_email: str = "",
    prefix: str = "[MRS:",
) -> dict[str, Any]:
    """Compile YAML into Outlook rules that keep their meaning, in the evaluation order of the rule engine.

    Inside one folder (same actions), single-condition rules on the same Outlook condition and with the same
    exceptions merge into one Outlook rule. Multi-condition rules stay separate to preserve AND.
    """
    compiled: list[dict[str, Any]] = []
    runner_only: list[NativeCompatItem] = []
    per_folder: dict[str, dict[str, Any]] = {}
    preempted: list[str] = []
    used_names: set[str] = set()

    for fpath, target_path, node, _, _, _ in ordered_evaluation_nodes(doc):
        earlier_runner_only = bool(runner_only)
        buckets: dict[str, dict[str, Any]] = {}
        combined: list[dict[str, Any]] = []
        folder_runner_count = 0
        folder_compat_count = 0

        for entry in node.rules:
            if not entry.enabled:
                continue
            lbl = rule_display_label(entry)
            ok, reason = _check_node_rule(entry, node, doc.variables, me_email)
            if not ok:
                folder_runner_count += 1
                runner_only.append(
                    NativeCompatItem(
                        folder_path=fpath, rule_id=entry.id, rule_label=lbl, compatible=False, reason=reason
                    )
                )
                continue

            folder_compat_count += 1
            alternatives, exceptions = _compile_entry(entry, doc.variables, me_email)
            for conditions in alternatives:
                if len(conditions) > 1:
                    combined.append(
                        {
                            "conditions": conditions,
                            "exceptions": exceptions,
                            "kind": "combined",
                            "suffix": lbl,
                            "ids": [entry.id],
                            "labels": [lbl],
                        }
                    )
                    continue
                key, values = next(iter(conditions.items()))
                normalized = {k: sorted(v.lower() for v in vals) for k, vals in exceptions.items()}
                bucket_key = json.dumps([key, normalized], sort_keys=True)
                kind, title = _BUCKET_KINDS[key]
                bucket = buckets.setdefault(
                    bucket_key,
                    {
                        "conditions": {},
                        "exceptions": exceptions,
                        "kind": kind,
                        "suffix": f"{title}: {lbl}" if exceptions else title,
                        "ids": [],
                        "labels": [],
                    },
                )
                _add_condition(bucket["conditions"], key, values)
                bucket["ids"].append(entry.id)
                bucket["labels"].append(lbl)

        drafts = [*buckets.values(), *combined]
        folder_compiled = [
            _build_compiled_rule(
                draft,
                _unique_rule_name(prefix, fpath, "" if len(drafts) == 1 else draft["suffix"], used_names),
                fpath,
                target_path,
                node,
            )
            for draft in drafts
        ]

        compiled.extend(folder_compiled)
        if earlier_runner_only and folder_compiled:
            preempted.append(fpath)
        per_folder[fpath] = {
            "native_rule_count": len(folder_compiled),
            "consolidated_conditions": folder_compat_count,
            "runner_only_count": folder_runner_count,
            "compiled_names": [c["rule_name"] for c in folder_compiled],
        }

    return {
        "compiled_rules": compiled,
        "runner_only_rules": [r.model_dump() for r in runner_only],
        "per_folder": per_folder,
        "precedence_warning": (
            "Some higher-priority rules cannot be created in Outlook, so these folders may receive their mail: "
            f"{', '.join(preempted)}."
            if preempted
            else ""
        ),
        "native_rule_count": len(compiled),
        "consolidated_conditions": sum(v["consolidated_conditions"] for v in per_folder.values()),
        "runner_only_count": len(runner_only),
    }
