"""Managed Outlook rules: compare YAML with Outlook, preview, apply, run, back up.

YAML is the source of truth. Only rules named `[MRS:...]` are read or changed.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from ..connectors.base import OperationPendingError
from .conflict_detector import OUTLOOK_CONDITIONS, compile_native_rules_plan
from .models import ActionConfig, MailMessage, RulesDocument
from .rule_engine import ordered_evaluation_nodes
from .yaml_store import atomic_write_text, iter_tree, normalize_folder_path, rule_display_label

if TYPE_CHECKING:
    from .workspace import WorkspaceManager

MRS_PREFIX = "[MRS:"
STATE_FILE = "outlook-rules-state.json"
BACKUP_DIR = "rule-backups"
MAX_BACKUPS = 20

_CONDITION_LABELS = {
    "from": "Sender",
    "sender_address": "Sender address contains",
    "subject": "Subject contains",
    "body": "Body contains",
    "recipient_address": "To/Cc address contains",
    "message_header": "Message header contains",
}
_apply_lock = threading.Lock()


class RulesNotSupportedError(RuntimeError):
    """The mail account does not let programs read or write Outlook rules."""


class StalePreviewError(ValueError):
    """YAML or Outlook changed after the preview was made."""


# ---------------------------------------------------------------------------
# Normalised rules (same shape for "wanted by YAML" and "found in Outlook")
# ---------------------------------------------------------------------------

def empty_conditions() -> dict[str, Any]:
    return {**{key: [] for key in OUTLOOK_CONDITIONS}, "has_attachment": False}


def desired_rule(
    compiled: dict[str, Any], order: int, store_name: str, store_path: str, root_subfolder: str
) -> dict[str, Any]:
    path = compiled["target_folder_path"]
    target = {
        "store": store_name,
        "store_path": store_path,
        "path": normalize_folder_path(f"{root_subfolder}/{path}" if root_subfolder else path),
    }
    actions = compiled["outlook_actions"]
    return {
        "name": compiled["rule_name"],
        "enabled": True,
        "order": order,
        "conditions": copy.deepcopy(compiled["conditions"]),
        "exceptions": copy.deepcopy(compiled["exceptions"]),
        "actions": {
            "move_to": target if actions["move_to_folder"] else None,
            "copy_to": dict(target) if actions["copy_to_folder"] else None,
            "categories": list(actions["categories"]),
            "flag": actions["flag"],
            # First match wins, exactly like the rule engine
            "stop": True,
        },
        "other": [],
    }


def _same_store(a: dict[str, str], b: dict[str, str]) -> bool:
    if a["store_path"] and b["store_path"]:
        return os.path.normcase(a["store_path"]) == os.path.normcase(b["store_path"])
    return a["store"].strip().lower() == b["store"].strip().lower()


def _same_folder(a: Optional[dict[str, str]], b: Optional[dict[str, str]]) -> bool:
    if a is None or b is None:
        return a is b
    return _same_store(a, b) and a["path"].lower() == b["path"].lower()


def _folder_text(folder: Optional[dict[str, str]]) -> str:
    if folder is None:
        return "(none)"
    return f"{folder['store']}/{folder['path']}" if folder["store"] else "(missing folder)"


def _value_changes(label: str, wanted: list[str], found: list[str]) -> list[str]:
    want = {v.lower(): v for v in wanted}
    have = {v.lower(): v for v in found}
    parts = [f"+ {want[k]}" for k in want if k not in have] + [f"- {have[k]}" for k in have if k not in want]
    return [f"{label}: {', '.join(parts)}"] if parts else []


def rule_differences(wanted: dict[str, Any], found: dict[str, Any]) -> list[str]:
    """Readable changes needed to turn `found` into `wanted` (order excluded); empty when equivalent."""
    details: list[str] = []
    if found.get("broken"):
        details.append(f"The rule cannot be read in Outlook: {found['broken']}")
    if wanted["enabled"] != found["enabled"]:
        details.append("Turn the rule on" if wanted["enabled"] else "Turn the rule off")
    for block, prefix in (("conditions", ""), ("exceptions", "Except - ")):
        for key, label in _CONDITION_LABELS.items():
            details += _value_changes(prefix + label, wanted[block][key], found[block][key])
        if wanted[block]["has_attachment"] != found[block]["has_attachment"]:
            sign = "+" if wanted[block]["has_attachment"] else "-"
            details.append(f"{prefix}{sign} Has attachment")
    for key, label in (("move_to", "Move to"), ("copy_to", "Copy to")):
        if not _same_folder(wanted["actions"][key], found["actions"][key]):
            details.append(
                f"{label}: {_folder_text(found['actions'][key])} -> {_folder_text(wanted['actions'][key])}"
            )
    details += _value_changes("Category", wanted["actions"]["categories"], found["actions"]["categories"])
    for key, label in (("flag", "Flag for follow-up"), ("stop", "Stop processing more rules")):
        if wanted["actions"][key] != found["actions"][key]:
            details.append(f"{'+' if wanted['actions'][key] else '-'} {label}")
    if sorted(wanted["other"]) != sorted(found["other"]):
        details.append("Remove conditions or actions that were added in Outlook")
    return details


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _fingerprint(rule: dict[str, Any], with_target: bool = True) -> str:
    def block(values: dict[str, Any]) -> dict[str, Any]:
        return {k: sorted({x.lower() for x in v}) if isinstance(v, list) else v for k, v in values.items()}

    def folder(value: Optional[dict[str, str]]) -> Any:
        if value is None:
            return None
        store = os.path.normcase(value["store_path"]) or value["store"].strip().lower()
        return [store, value["path"].lower()] if with_target else True

    actions = rule["actions"]
    return _hash(
        {
            "enabled": rule["enabled"],
            "conditions": block(rule["conditions"]),
            "exceptions": block(rule["exceptions"]),
            "move_to": folder(actions["move_to"]),
            "copy_to": folder(actions["copy_to"]),
            "categories": sorted(c.lower() for c in actions["categories"]),
            "flag": actions["flag"],
            "stop": actions["stop"],
            "other": sorted(rule["other"]),
            "broken": bool(rule.get("broken")),
        }
    )


def verify_rule(wanted: dict[str, Any], found: dict[str, Any]) -> list[str]:
    """Like `rule_differences`, but tolerates Exchange reporting senders as X.500 names."""
    seen = copy.deepcopy(found)
    for block in ("conditions", "exceptions"):
        if len(seen[block]["from"]) == len(wanted[block]["from"]):
            seen[block]["from"] = wanted[block]["from"]
    return rule_differences(wanted, seen)


def _moved_names(wanted: list[str], found: list[str]) -> set[str]:
    """Names whose relative position differs, as few as possible."""
    keep: set[str] = set()
    for match in SequenceMatcher(None, wanted, found, autojunk=False).get_matching_blocks():
        keep.update(wanted[match.a : match.a + match.size])
    return set(wanted) - keep


# ---------------------------------------------------------------------------
# Workspace side
# ---------------------------------------------------------------------------

@dataclass
class _Context:
    conn: Any
    data_dir: Path
    doc: RulesDocument
    plan: dict[str, Any]
    desired: list[dict[str, Any]]
    folder_of: dict[str, str]
    warnings: list[str]
    target_name: str
    target_path: str
    root_subfolder: str
    me_email: str

    @property
    def target(self) -> dict[str, str]:
        return {"store": self.target_name, "store_path": self.target_path, "path": ""}


def _load_context(ws: "WorkspaceManager") -> _Context:
    with ws.lock:
        doc, warnings = ws.effective_doc()
        cfg = ws.storage_config
        conn = ws.get_connector()
        data_dir = Path(ws.data_dir)
    active = cfg.store_policy.active_store
    name, path, root = (active.name, active.path, active.root_subfolder) if active else ("", "", "")
    plan = compile_native_rules_plan(doc, me_email=cfg.me, prefix=MRS_PREFIX)
    compiled = plan["compiled_rules"]
    return _Context(
        conn=conn,
        data_dir=data_dir,
        doc=doc,
        plan=plan,
        desired=[desired_rule(c, i, name, path, root) for i, c in enumerate(compiled, start=1)],
        folder_of={c["rule_name"]: c["folder_path"] for c in compiled},
        warnings=list(warnings),
        target_name=name,
        target_path=path,
        root_subfolder=root,
        me_email=cfg.me,
    )


def _read_actual(conn: Any) -> tuple[bool, str, list[dict[str, Any]]]:
    try:
        rules = conn.read_managed_rules()
    except NotImplementedError:
        return False, "This mail connector does not support Outlook rules.", []
    except RulesNotSupportedError as exc:
        return False, str(exc), []
    except Exception as exc:
        return False, f"Could not read the rules from Outlook: {exc}", []
    return True, "", sorted(rules, key=lambda r: r["order"])


def _load_snapshot(data_dir: Path) -> dict[str, Any]:
    empty: dict[str, Any] = {"target": None, "order": [], "rules": {}}
    try:
        data = json.loads((data_dir / STATE_FILE).read_text(encoding="utf-8"))
        return {**empty, **data} if isinstance(data, dict) else empty
    except (OSError, ValueError):
        return empty


def _save_snapshot(ctx: _Context, actual: list[dict[str, Any]]) -> None:
    by_name = {r["name"]: r for r in actual}
    rules = {
        d["name"]: {
            "folder_path": ctx.folder_of[d["name"]],
            "desired": _fingerprint(d),
            "actual": _fingerprint(by_name[d["name"]]),
            "actual_body": _fingerprint(by_name[d["name"]], with_target=False),
        }
        for d in ctx.desired
        if d["name"] in by_name
    }
    state = {
        "applied_at": datetime.now().isoformat(timespec="seconds"),
        "target": ctx.target,
        "order": [r["name"] for r in sorted(actual, key=lambda r: r["order"])],
        "rules": rules,
    }
    atomic_write_text(ctx.data_dir / STATE_FILE, json.dumps(state, indent=2, ensure_ascii=False))


def _save_backup(data_dir: Path, rules: list[dict[str, Any]]) -> str:
    folder = data_dir / BACKUP_DIR
    path = folder / f"rules-{datetime.now():%Y%m%d-%H%M%S-%f}.json"
    atomic_write_text(path, json.dumps(rules, indent=2, ensure_ascii=False))
    for old in sorted(folder.glob("rules-*.json"))[:-MAX_BACKUPS]:
        old.unlink(missing_ok=True)
    return str(path)


def _owner_folder(name: str, snapshot: dict[str, Any]) -> str:
    known = snapshot["rules"].get(name)
    if known:
        return str(known["folder_path"])
    return name[len(MRS_PREFIX) :].split("]", 1)[0]


@dataclass
class _Comparison:
    states: dict[str, str]  # applied | pending | modified, per wanted rule
    found: dict[str, dict[str, Any]]
    extra: list[dict[str, Any]]  # in Outlook but not wanted: removed from YAML, or duplicates
    moved: set[str]
    target_changed: bool


def _compare(ctx: _Context, actual: list[dict[str, Any]], snapshot: dict[str, Any]) -> _Comparison:
    wanted_names = [d["name"] for d in ctx.desired]
    found: dict[str, dict[str, Any]] = {}
    extra: list[dict[str, Any]] = []
    for rule in actual:
        if rule["name"] in wanted_names and rule["name"] not in found:
            found[rule["name"]] = rule
        else:
            extra.append(rule)
    duplicates = {r["name"] for r in extra if r["name"] in found}

    found_order = [r["name"] for r in actual if found.get(r["name"]) is r]
    moved = _moved_names([n for n in wanted_names if n in found], found_order)
    snapshot_order = [n for n in snapshot["order"] if n in found]
    moved_in_outlook = _moved_names(snapshot_order, [n for n in found_order if n in snapshot_order])

    targets = [r["actions"][k] for r in actual for k in ("move_to", "copy_to") if r["actions"][k]]
    old_target = snapshot["target"]
    snapshot_target_changed = bool(actual and old_target and not _same_store(old_target, ctx.target))
    target_changed = snapshot_target_changed or any(t["store"] and not _same_store(t, ctx.target) for t in targets)

    states: dict[str, str] = {}
    for wanted in ctx.desired:
        name = wanted["name"]
        rule = found.get(name)
        saved = snapshot["rules"].get(name)
        if rule is None:
            # Applied earlier and now gone: somebody deleted it in Outlook
            states[name] = "modified" if saved else "pending"
            continue
        if name in duplicates or name in moved_in_outlook:
            states[name] = "modified"
        elif saved and _fingerprint(rule) == saved["actual"]:
            states[name] = "applied" if _fingerprint(wanted) == saved["desired"] else "pending"
        elif not rule_differences(wanted, rule):
            states[name] = "applied"
        elif saved and not (snapshot_target_changed and _fingerprint(rule, False) == saved["actual_body"]):
            states[name] = "modified"
        else:
            states[name] = "pending"
        if states[name] == "applied" and name in moved:
            states[name] = "pending"
    return _Comparison(states, found, extra, moved, bool(actual) and target_changed)


def _unsupported_by_folder(ctx: _Context) -> dict[str, list[dict[str, str]]]:
    out: dict[str, list[dict[str, str]]] = {}
    for item in ctx.plan["runner_only_rules"]:
        out.setdefault(item["folder_path"], []).append({"rule_label": item["rule_label"], "reason": item["reason"]})
    # Rules that failed validation are kept disabled by the YAML loader, so the compiler never sees them
    for fpath, _, node, _, _, _ in ordered_evaluation_nodes(ctx.doc):
        for entry in node.rules:
            if entry.invalid_raw is not None:
                out.setdefault(fpath, []).append(
                    {"rule_label": rule_display_label(entry), "reason": "The rule is invalid in YAML."}
                )
    return out


def get_status(ws: "WorkspaceManager") -> dict[str, Any]:
    ctx = _load_context(ws)
    supported, message, actual = _read_actual(ctx.conn)
    snapshot = _load_snapshot(ctx.data_dir)
    cmp = _compare(ctx, actual, snapshot)
    unsupported = _unsupported_by_folder(ctx)
    extra_folders = {_owner_folder(r["name"], snapshot) for r in cmp.extra}

    folders: list[dict[str, Any]] = []
    counts = {"applied": 0, "pending": 0, "modified": 0, "unsupported": 0}
    for fpath, _, _, _ in iter_tree(ctx.doc.tree):
        names = [n for n, folder in ctx.folder_of.items() if folder == fpath]
        states = {cmp.states[n] for n in names}
        if "modified" in states:
            state = "modified"
        elif "pending" in states or fpath in extra_folders:
            state = "pending"
        elif names:
            state = "applied"
        elif unsupported.get(fpath):
            state = "unsupported"
        else:
            state = "empty"
        if state in counts:
            counts[state] += 1
        folders.append(
            {
                "folder_path": fpath,
                "state": state,
                "rule_names": names,
                "unsupported": unsupported.get(fpath, []),
            }
        )
    if supported and not ctx.target_name:
        message = "No active PST is selected."
    return {
        "supported": supported,
        "message": message,
        "target_store": ctx.target_name,
        "folders": folders,
        "stale_rules": [r["name"] for r in cmp.extra if r["name"] not in cmp.states],
        "counts": counts,
        "target_store_changed": cmp.target_changed,
    }


def _token(ctx: _Context, actual: list[dict[str, Any]]) -> str:
    # Absolute order is left out: it changes when the user adds a rule of their own
    found = [{k: v for k, v in r.items() if k != "order"} for r in actual]
    return _hash([ctx.desired, found])


def _describe(rule: dict[str, Any]) -> list[str]:
    blank = {
        "enabled": True,
        "conditions": empty_conditions(),
        "exceptions": empty_conditions(),
        "actions": {"move_to": None, "copy_to": None, "categories": [], "flag": False, "stop": True},
        "other": [],
    }
    details = rule_differences(rule, blank)
    return [d.replace("(none) -> ", "") for d in details]


def get_preview(ws: "WorkspaceManager") -> dict[str, Any]:
    ctx = _load_context(ws)
    supported, message, actual = _read_actual(ctx.conn)
    unsupported = [
        {"folder_path": fpath, **item} for fpath, items in _unsupported_by_folder(ctx).items() for item in items
    ]
    if not supported:
        return {
            "supported": False,
            "message": message,
            "changes": [],
            "unsupported": unsupported,
            "warnings": ctx.warnings,
            "token": "",
        }

    snapshot = _load_snapshot(ctx.data_dir)
    cmp = _compare(ctx, actual, snapshot)
    changes: list[dict[str, Any]] = []

    def add(action: str, name: str, folder: str, details: list[str]) -> None:
        changes.append({"action": action, "rule_name": name, "folder_path": folder, "details": details})

    for wanted in ctx.desired:
        name = wanted["name"]
        folder = ctx.folder_of[name]
        rule = cmp.found.get(name)
        if rule is None:
            note = ["The rule was deleted in Outlook"] if cmp.states[name] == "modified" else []
            add("add", name, folder, note + _describe(wanted))
            continue
        saved = snapshot["rules"].get(name)
        in_sync = bool(
            saved and _fingerprint(rule) == saved["actual"] and _fingerprint(wanted) == saved["desired"]
        )
        details = [] if in_sync else rule_differences(wanted, rule)
        if details:
            note = ["The rule was edited in Outlook"] if cmp.states[name] == "modified" else []
            add("update", name, folder, note + details)
        elif name in cmp.moved:
            add("reorder", name, folder, [f"Move to position {wanted['order']}"])
    for rule in cmp.extra:
        reason = "Duplicate of another rule" if rule["name"] in cmp.states else "No longer in YAML"
        add("remove", rule["name"], _owner_folder(rule["name"], snapshot), [reason])

    warnings = list(ctx.warnings)
    if not ctx.target_name:
        warnings.append("No active PST is selected, so the rules cannot be applied.")
    if ctx.plan["precedence_warning"]:
        warnings.append(ctx.plan["precedence_warning"])
    if any(
        v.startswith("@")
        for d in ctx.desired
        for block in ("conditions", "exceptions")
        for v in d[block]["sender_address"]
    ):
        warnings.append(
            "Outlook matches domains as part of the address: '@example.com' also matches '@example.com.vn'."
        )
    if [r["order"] for r in actual] != list(range(1, len(actual) + 1)):
        warnings.append("Applying moves the rules of this app above your own Outlook rules.")
    return {
        "supported": True,
        "message": f"{len(changes)} change(s) to apply." if changes else "Outlook already matches the YAML rules.",
        "changes": changes,
        "unsupported": unsupported,
        "warnings": warnings,
        "token": _token(ctx, actual),
    }


def apply_rules(ws: "WorkspaceManager", token: str) -> dict[str, Any]:
    def result(ok: bool, message: str, errors: list[str], backup: str = "", applied: int = 0, removed: int = 0) -> dict[str, Any]:
        return {
            "ok": ok,
            "applied": applied,
            "removed": removed,
            "errors": errors,
            "backup_file": backup,
            "message": message,
        }

    with _apply_lock:
        supported, message, _ = _read_actual(ws.get_connector())
        if not supported:
            return result(False, message, [message])
        # Re-opens an existing PST; raises when the file is gone instead of creating it
        ws.ensure_active_store_attached()
        ctx = _load_context(ws)
        supported, message, actual = _read_actual(ctx.conn)
        if not supported:
            return result(False, message, [message])
        if token != _token(ctx, actual):
            raise StalePreviewError("The rules changed after this preview. Please preview again.")
        if not ctx.target_name and ctx.desired:
            message = "No active PST is selected. Choose one before applying rules."
            return result(False, message, [message])

        backup = _save_backup(ctx.data_dir, ctx.conn.backup_managed_rules())

        def finish(outcome: dict[str, Any]) -> None:
            if outcome["ok"]:
                _save_snapshot(ctx, outcome["rules"])

        try:
            outcome = ctx.conn.apply_managed_rules(ctx.plan["compiled_rules"], ctx.target_name, ctx.root_subfolder)
        except OperationPendingError as exc:
            exc.future.add_done_callback(lambda fut: None if fut.exception() else finish(fut.result()))
            message = "Outlook is still saving the rules. Refresh the status in a moment."
            return result(False, message, [message], backup)
        except Exception as exc:
            return result(False, f"The rules were not changed: {exc}", [str(exc)], backup)

        finish(outcome)
        if outcome["ok"]:
            skipped = len(ctx.plan["runner_only_rules"])
            message = f"Applied {outcome['applied']} rule(s) to Outlook." + (
                f" {skipped} YAML rule(s) cannot be created in Outlook." if skipped else ""
            )
        else:
            message = outcome["message"]
        return result(outcome["ok"], message, outcome["errors"], backup, outcome["applied"], outcome["removed"])


def run_rules_now(
    ws: "WorkspaceManager", rule_names: list[str], store: str = "", folder_path: str = ""
) -> dict[str, Any]:
    if any(not name.startswith(MRS_PREFIX) for name in rule_names):
        raise ValueError("Only rules created by this app can be run here.")
    conn = ws.get_connector()
    with ws._exclusive_run():
        try:
            outcome = conn.run_managed_rules(rule_names, store, folder_path)
        except RulesNotSupportedError as exc:
            outcome = {"executed": [], "errors": [str(exc)]}
        except NotImplementedError:
            outcome = {"executed": [], "errors": ["This mail connector does not support Outlook rules."]}
        finally:
            ws.invalidate_inbox_cache()
    executed, errors = outcome["executed"], outcome["errors"]
    if errors:
        message = f"Ran {len(executed)} rule(s), {len(errors)} problem(s): {errors[0]}"
    elif executed:
        message = f"Outlook ran {len(executed)} rule(s). This cannot be undone here."
    else:
        message = "There are no applied rules to run."
    return {"ok": not errors, "executed": executed, "errors": errors, "message": message}


def get_capabilities() -> dict[str, Any]:
    conditions = [
        "from (full address)",
        "from_domain",
        "subject contains",
        "body contains",
        "to_cc contains",
        "header contains (all headers)",
        "has_attachment: true",
        "ALL of different fields",
        "ANY (split into several rules when the fields differ)",
    ]
    return {
        "conditions": conditions,
        "exceptions": conditions[:7],
        "actions": ["move to folder", "copy to folder", "category", "flag for follow-up (no date)", "stop processing"],
        "not_supported": [
            {"name": "regex", "reason": "Outlook rules do not support regular expressions."},
            {"name": "attachment_ext", "reason": "Outlook rules cannot check attachment file types."},
            {"name": "has_attachment: false", "reason": "Outlook rules cannot check for 'no attachment'."},
            {"name": "to / cc alone", "reason": "Outlook checks To and Cc together; use to_cc."},
            {"name": "one named header", "reason": "Outlook searches all message headers together."},
            {"name": "sender display name", "reason": "Outlook rules match sender addresses."},
            {"name": "equals / starts_with / ends_with", "reason": "Outlook only checks whether text is contained."},
            {"name": "case_sensitive", "reason": "Outlook rules ignore upper/lower case."},
            {"name": "ALL on the same field", "reason": "Outlook combines values of one field with OR."},
            {"name": "_inherit_parent", "reason": "Outlook rules cannot depend on another rule."},
            {"name": "mark_read", "reason": "Outlook does not let programs create rules that mark mail as read."},
            {"name": "copy with flag or category", "reason": "Outlook would also change the original mail."},
            {"name": "split by year", "reason": "Outlook rules have no year condition; use the year split tool."},
        ],
    }


# ---------------------------------------------------------------------------
# Connector side, shared by real Outlook and the sandbox
# ---------------------------------------------------------------------------

def sync_via_managed_rules(
    conn: Any, doc: RulesDocument, target_store_name: str, root_subfolder: str, dry_run: bool, me_email: str
) -> dict[str, Any]:
    """Old `/api/stores/native-sync` response, produced by the managed-rule code."""
    plan = compile_native_rules_plan(doc, me_email=me_email, prefix=MRS_PREFIX)
    total, skipped = len(plan["compiled_rules"]), len(plan["runner_only_rules"])
    response = {
        "supported": True,
        "dry_run": dry_run,
        "target_store": target_store_name,
        "synced_count": 0,
        "consolidated_conditions": plan["consolidated_conditions"],
        "skipped_runner_only": skipped,
        "compiled_rules": plan["compiled_rules"],
        "runner_only_rules": plan["runner_only_rules"],
        "errors": [],
    }
    source = f"{plan['consolidated_conditions']} condition(s)"
    try:
        if dry_run:
            conn.read_managed_rules()
            response["synced_count"] = total
            response["message"] = (
                f"[Preview] Consolidates {source} into {total} Outlook rule(s) targeting '{target_store_name}'; "
                f"{skipped} rule(s) cannot be created in Outlook. {plan['precedence_warning']}"
            ).strip()
            return response
        outcome = conn.apply_managed_rules(plan["compiled_rules"], target_store_name, root_subfolder)
    except RulesNotSupportedError as exc:
        response.update(
            supported=False, skipped_runner_only=plan["consolidated_conditions"] + skipped, message=str(exc)
        )
        return response
    response.update(synced_count=outcome["applied"], errors=outcome["errors"])
    response["message"] = (
        f"Rebuilt {total} Outlook rule(s) (from {source}) targeting '{target_store_name}'. "
        f"{plan['precedence_warning']}".strip()
        if outcome["ok"]
        else outcome["message"]
    )
    return response


def rule_matches_mail(rule: dict[str, Any], mail: MailMessage) -> bool:
    """Evaluate a normalised rule the way Outlook does: OR inside a condition, AND across, any exception blocks."""
    headers = "\n".join(f"{k}: {v}" for k, v in mail.headers.items())
    texts = {
        "sender_address": [mail.sender_email],
        "subject": [mail.subject],
        "body": [mail.body_text or mail.body_preview],
        "recipient_address": [*mail.to, *mail.cc],
        "message_header": [headers],
    }

    def results(block: dict[str, Any]) -> list[bool]:
        out = [any(v.lower() in t.lower() for v in block[key] for t in texts[key]) for key in texts if block[key]]
        if block["from"]:
            out.append(mail.sender_email.strip().lower() in {v.lower() for v in block["from"]})
        if block["has_attachment"]:
            out.append(mail.has_attachment)
        return out

    required = results(rule["conditions"])
    return bool(required) and all(required) and not any(results(rule["exceptions"]))


class SandboxRulesMixin:
    """In-memory managed rules for demo mode. Needs the other SandboxConnector methods."""

    def _rules(self) -> list[dict[str, Any]]:
        return self.__dict__.setdefault("_managed_rules", [])

    def read_managed_rules(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._rules())

    def backup_managed_rules(self) -> list[dict[str, Any]]:
        return self.read_managed_rules()

    def apply_managed_rules(
        self, compiled: list[dict[str, Any]], target_store_name: str, root_subfolder: str
    ) -> dict[str, Any]:
        store = next((s for s in self.list_stores() if s.name.lower() == target_store_name.lower()), None)  # type: ignore[attr-defined]
        errors: list[str] = []
        staged: list[dict[str, Any]] = []
        for order, item in enumerate(compiled, start=1):
            try:
                rule = desired_rule(item, order, target_store_name, store.file_path if store else "", root_subfolder)
                target = rule["actions"]["move_to"] or rule["actions"]["copy_to"]
                if target:
                    self.ensure_folder_path(target_store_name, target["path"])  # type: ignore[attr-defined]
                staged.append(rule)
            except Exception as exc:
                errors.append(f"{item['rule_name']}: {exc}")
        if errors:
            return failed_apply(errors, self.read_managed_rules())
        names = {r["name"] for r in staged}
        removed = sum(r["name"] not in names for r in self._rules())
        self.__dict__["_managed_rules"] = staged
        return {
            "ok": True,
            "applied": len(staged),
            "removed": removed,
            "errors": [],
            "message": "",
            "rules": self.read_managed_rules(),
        }

    def run_managed_rules(self, rule_names: list[str], store_name: str, folder_path: str) -> dict[str, Any]:
        rules = self._rules()
        known = {r["name"] for r in rules}
        errors = [f"{name}: not found in Outlook" for name in rule_names if name not in known]
        executed: list[str] = []
        for rule in rules:
            if rule["name"] not in rule_names if rule_names else not rule["enabled"]:
                continue
            actions = rule["actions"]
            target = actions["move_to"] or actions["copy_to"]
            for mail in self.fetch_mails(store_name, folder_path or "Inbox", limit=100_000):  # type: ignore[attr-defined]
                if not rule_matches_mail(rule, mail):
                    continue
                if target:
                    config = ActionConfig(
                        copy_instead=actions["move_to"] is None,
                        flag=actions["flag"],
                        category=", ".join(actions["categories"]) or None,
                    )
                    self.move_mail(mail, target["store"], target["path"], config)  # type: ignore[attr-defined]
                else:
                    stored = self._mails[mail.entry_id]  # type: ignore[attr-defined]
                    stored.categories = list(dict.fromkeys([*stored.categories, *actions["categories"]]))
            executed.append(rule["name"])
        return {"executed": executed, "errors": errors}

    def sync_native_rules(
        self,
        doc: RulesDocument,
        target_store_name: str,
        root_subfolder: str = "",
        dry_run: bool = False,
        me_email: str = "",
    ) -> dict[str, Any]:
        return sync_via_managed_rules(self, doc, target_store_name, root_subfolder, dry_run, me_email)


def failed_apply(errors: list[str], rules: list[dict[str, Any]], saved: bool = False) -> dict[str, Any]:
    state = "were saved but Outlook did not keep them as expected" if saved else "were NOT changed"
    return {
        "ok": False,
        "applied": 0,
        "removed": 0,
        "errors": errors,
        "message": f"The Outlook rules {state} because of {len(errors)} error(s): {'; '.join(errors[:3])}",
        "rules": rules,
    }
