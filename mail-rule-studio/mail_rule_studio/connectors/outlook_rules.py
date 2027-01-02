"""Outlook COM part of rule management: read, replace, run and inspect rules of the default account.

Uses only members documented in the Outlook object model. Managed rules are the ones named `[MRS:...]`.
"""

from __future__ import annotations

from typing import Any

from ..core.conflict_detector import OUTLOOK_CONDITIONS
from ..core.models import RescuedOutlookRule, RulesDocument
from ..core.outlook_rules import (
    MRS_PREFIX,
    RulesNotSupportedError,
    desired_rule,
    empty_conditions,
    failed_apply,
    sync_via_managed_rules,
    verify_rule,
)
from .base import OperationPendingError
from .outlook_year_split import escape_folder_name

OL_RULE_RECEIVE = 0
OL_FOLDER_CLASS = 2
OL_MARK_NO_DATE = 4
OL_RULE_EXECUTE_ALL_MESSAGES = 0
PR_SMTP_ADDRESS = "http://schemas.microsoft.com/mapi/proptag/0x39FE001E"

# olRuleConditionType values this app writes: From, Subject, Body, MessageHeader, RecipientAddress, SenderAddress,
# HasAttachment. 27/28 (local/other machine) are set by Outlook itself on client-side rules.
KNOWN_CONDITION_TYPES = {1, 2, 13, 15, 16, 17, 20, 27, 28}
# olRuleActionType values this app writes: MoveToFolder, AssignToCategory, CopyToFolder, Stop, MarkAsTask
KNOWN_ACTION_TYPES = {1, 2, 5, 21, 41}


def _as_list(value: Any) -> list[str]:
    if not value:
        return []
    return [value] if isinstance(value, str) else [str(v) for v in value]


def _recipient_address(recipient: Any) -> str:
    address = str(recipient.Address or "")
    if "@" not in address:
        # Exchange senders resolve to an X.500 name
        try:
            address = str(recipient.PropertyAccessor.GetProperty(PR_SMTP_ADDRESS) or "") or address
        except Exception:
            pass
    return address or str(recipient.Name)


def _folder_ref(action: Any) -> dict[str, str]:
    """Where a move/copy action points; empty when the folder or its PST is gone."""
    try:
        folder = action.Folder
        if folder is None:
            raise ValueError("missing folder")
        store = folder.Store
        names: list[str] = []
        current = folder
        # The last name is the store root
        while current is not None and getattr(current, "Class", None) == OL_FOLDER_CLASS:
            names.append(escape_folder_name(str(current.Name)))
            current = current.Parent
        return {
            "store": str(store.DisplayName),
            "store_path": _store_path(store),
            "path": "/".join(reversed(names[:-1])),
        }
    except Exception:
        return {"store": "", "store_path": "", "path": ""}


def _store_path(store: Any) -> str:
    try:
        return str(store.FilePath or "")
    except Exception:
        return ""


def _read_conditions(block: Any) -> tuple[dict[str, Any], list[str]]:
    values = empty_conditions()
    for key, member in OUTLOOK_CONDITIONS.items():
        cond = getattr(block, member)
        if not cond.Enabled:
            continue
        if key == "from":
            recipients = cond.Recipients
            values[key] = [_recipient_address(recipients.Item(i)) for i in range(1, int(recipients.Count) + 1)]
        else:
            values[key] = _as_list(cond.Address if key in ("sender_address", "recipient_address") else cond.Text)
    values["has_attachment"] = bool(block.HasAttachment.Enabled)
    other = _unknown_types(block, "ConditionType", KNOWN_CONDITION_TYPES)
    return values, [f"condition {t}" for t in other]


def _unknown_types(block: Any, type_member: str, known: set[int]) -> list[int]:
    """Enabled conditions/actions this app never creates, i.e. added by hand in Outlook."""
    found: list[int] = []
    for i in range(1, int(block.Count) + 1):
        try:
            item = block.Item(i)
            kind = int(getattr(item, type_member))
            if item.Enabled and kind not in known:
                found.append(kind)
        except Exception:
            continue
    return found


def _read_rule(rule: Any, order: int) -> dict[str, Any]:
    result: dict[str, Any] = {
        "name": str(rule.Name),
        "enabled": False,
        "order": order,
        "conditions": empty_conditions(),
        "exceptions": empty_conditions(),
        "actions": {"move_to": None, "copy_to": None, "categories": [], "flag": False, "stop": False},
        "other": [],
    }
    try:
        result["enabled"] = bool(rule.Enabled)
        result["conditions"], other = _read_conditions(rule.Conditions)
        result["exceptions"], other_exceptions = _read_conditions(rule.Exceptions)
        actions = rule.Actions
        category = actions.AssignToCategory
        result["actions"] = {
            "move_to": _folder_ref(actions.MoveToFolder) if actions.MoveToFolder.Enabled else None,
            "copy_to": _folder_ref(actions.CopyToFolder) if actions.CopyToFolder.Enabled else None,
            "categories": _as_list(category.Categories) if category.Enabled else [],
            "flag": bool(actions.MarkAsTask.Enabled),
            "stop": bool(actions.Stop.Enabled),
        }
        result["other"] = [
            *other,
            *(f"exception {o}" for o in other_exceptions),
            *(f"action {t}" for t in _unknown_types(actions, "ActionType", KNOWN_ACTION_TYPES)),
        ]
    except Exception as exc:
        # One damaged rule must not hide the others
        result["broken"] = str(exc)
    return result


def _write_conditions(block: Any, values: dict[str, Any]) -> None:
    # Value first, then Enabled: Outlook rejects enabling an empty condition
    for key, member in OUTLOOK_CONDITIONS.items():
        if not values[key]:
            continue
        cond = getattr(block, member)
        if key == "from":
            recipients = cond.Recipients
            for address in values[key]:
                recipients.Add(address)
            if not recipients.ResolveAll():
                raise ValueError("Outlook could not resolve every sender address")
        elif key in ("sender_address", "recipient_address"):
            cond.Address = values[key]
        else:
            cond.Text = values[key]
        cond.Enabled = True
    if values["has_attachment"]:
        block.HasAttachment.Enabled = True


def _create_rule(rules: Any, wanted: dict[str, Any], folder: Any) -> Any:
    conditions = wanted["conditions"]
    if not any(conditions.values()):
        raise ValueError("rule has no condition and would match every mail")
    rule = rules.Create(wanted["name"], OL_RULE_RECEIVE)
    _write_conditions(rule.Conditions, conditions)
    _write_conditions(rule.Exceptions, wanted["exceptions"])

    actions = wanted["actions"]
    for key, member in (("move_to", "MoveToFolder"), ("copy_to", "CopyToFolder")):
        if actions[key]:
            action = getattr(rule.Actions, member)
            action.Folder = folder
            action.Enabled = True
    if actions["categories"]:
        category = rule.Actions.AssignToCategory
        category.Categories = actions["categories"]
        category.Enabled = True
    if actions["flag"]:
        task = rule.Actions.MarkAsTask
        task.MarkInterval = OL_MARK_NO_DATE
        task.FlagTo = "Follow up"
        task.Enabled = True
    rule.Actions.Stop.Enabled = True
    rule.Enabled = True
    return rule


def _get_rules(ns: Any) -> Any:
    try:
        return ns.DefaultStore.GetRules()
    except Exception as exc:
        raise RulesNotSupportedError(
            f"The default Outlook account does not give access to its rules ({exc}). "
            "Outlook may be offline, or the account type has no rules."
        ) from exc


def _rule_names(rules: Any) -> list[str]:
    return [str(rules.Item(i).Name) for i in range(1, int(rules.Count) + 1)]


def _read_managed(rules: Any) -> list[dict[str, Any]]:
    return [
        _read_rule(rules.Item(i), i) for i, name in enumerate(_rule_names(rules), start=1) if name.startswith(MRS_PREFIX)
    ]


def _verify(wanted: list[dict[str, Any]], found: list[dict[str, Any]]) -> list[str]:
    if [w["name"] for w in wanted] != [f["name"] for f in found]:
        return [f"Expected {len(wanted)} rule(s) in order, Outlook has {len(found)} or another order."]
    return [f"{w['name']}: {'; '.join(diff)}" for w, f in zip(wanted, found) if (diff := verify_rule(w, f))]


class OutlookRulesMixin:
    """Needs `_worker`, `_find_store`, `_find_folder` and `_open_folder` from the COM connector."""

    _worker: Any

    def read_managed_rules(self) -> list[dict[str, Any]]:
        return self._worker.submit(lambda app, ns: _read_managed(_get_rules(ns)), timeout=60.0)

    def backup_managed_rules(self) -> list[dict[str, Any]]:
        return self.read_managed_rules()

    def apply_managed_rules(
        self, compiled: list[dict[str, Any]], target_store_name: str, root_subfolder: str
    ) -> dict[str, Any]:
        def _run(app: Any, ns: Any) -> dict[str, Any]:
            rules = _get_rules(ns)
            before = _rule_names(rules)
            own_before = [n for n in before if not n.startswith(MRS_PREFIX)]
            errors: list[str] = []
            wanted: list[dict[str, Any]] = []
            folders: list[Any] = []
            try:
                store = self._find_store(ns, target_store_name) if compiled else None  # type: ignore[attr-defined]
                for order, item in enumerate(compiled, start=1):
                    rule = desired_rule(
                        item, order, str(store.DisplayName), _store_path(store), root_subfolder
                    )
                    target = rule["actions"]["move_to"] or rule["actions"]["copy_to"]
                    wanted.append(rule)
                    folders.append(
                        self._find_folder(store.GetRootFolder(), target["path"], create_missing=True)  # type: ignore[attr-defined]
                        if target
                        else None
                    )
            except Exception as exc:
                return failed_apply([str(exc)], [])

            # Everything below only changes this in-memory collection until Save.
            try:
                # By index from the end: names are not unique, and earlier indexes stay valid
                for i in range(len(before), 0, -1):
                    if before[i - 1].startswith(MRS_PREFIX):
                        rules.Remove(i)
            except Exception as exc:
                return failed_apply([f"Could not remove the old rules: {exc}"], [])

            created: list[Any] = [None] * len(wanted)
            # Backwards, because Rules.Create puts every new rule first
            for i in range(len(wanted) - 1, -1, -1):
                try:
                    created[i] = _create_rule(rules, wanted[i], folders[i])
                except Exception as exc:
                    errors.insert(0, f"{wanted[i]['name']}: {exc}")

            if not errors:
                try:
                    for position, rule in enumerate(created, start=1):
                        if int(rule.ExecutionOrder) != position:
                            rule.ExecutionOrder = position
                    errors = _verify(wanted, _read_managed(rules))
                    if [n for n in _rule_names(rules) if not n.startswith(MRS_PREFIX)] != own_before:
                        errors.append("The order of your own Outlook rules would change.")
                except Exception as exc:
                    errors.append(f"Could not set the rule order: {exc}")
            if errors:
                return failed_apply(errors, [])

            try:
                rules.Save(False)
            except Exception as exc:
                return failed_apply([f"Outlook refused to save the rules: {exc}"], [])

            try:
                saved = _get_rules(ns)
                found = _read_managed(saved)
                errors = _verify(wanted, found)
                if [n for n in _rule_names(saved) if not n.startswith(MRS_PREFIX)] != own_before:
                    errors.append("The list of your own Outlook rules is not the same as before.")
            except Exception as exc:
                found, errors = [], [f"Could not check the saved rules: {exc}"]
            if errors:
                return failed_apply(errors, found, saved=True)
            new_names = {w["name"] for w in wanted}
            return {
                "ok": True,
                "applied": len(wanted),
                "removed": sum(n.startswith(MRS_PREFIX) and n not in new_names for n in before),
                "errors": [],
                "message": "",
                "rules": found,
            }

        return self._worker.submit(_run, timeout=180.0)

    def run_managed_rules(self, rule_names: list[str], store_name: str, folder_path: str) -> dict[str, Any]:
        existing = self._worker.submit(
            lambda app, ns: [(r["name"], r["enabled"]) for r in _read_managed(_get_rules(ns))], timeout=60.0
        )
        known = {name for name, _ in existing}
        errors = [f"{name}: not found in Outlook" for name in rule_names if name not in known]
        # Always in Outlook's own order, so the first matching rule wins
        todo = [name for name, enabled in existing if (name in rule_names if rule_names else enabled)]
        executed: list[str] = []

        for name in todo:
            def _run(app: Any, ns: Any, name: str = name) -> None:
                store = self._find_store(ns, store_name) if store_name else ns.DefaultStore  # type: ignore[attr-defined]
                folder = self._open_folder(store, folder_path or "Inbox")  # type: ignore[attr-defined]
                rules = _get_rules(ns)
                position = _rule_names(rules).index(name) + 1
                rules.Item(position).Execute(False, folder, False, OL_RULE_EXECUTE_ALL_MESSAGES)

            try:
                self._worker.submit(_run, timeout=300.0)
                executed.append(name)
            except OperationPendingError:
                errors.append(f"{name}: Outlook is still running this rule; the remaining rules were not started.")
                break
            except Exception as exc:
                errors.append(f"{name}: {exc}")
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

    def inspect_existing_native_rules(self) -> tuple[bool, str, list[RescuedOutlookRule]]:
        def _run(app: Any, ns: Any) -> tuple[bool, str, list[RescuedOutlookRule]]:
            try:
                rules = ns.DefaultStore.GetRules()
            except Exception as exc:
                return (
                    False,
                    f"Default store (often IMAP) does not expose Native Rules via COM ({exc}). "
                    "Use Local Rule Runner or scan folder trees from an old PST file instead.",
                    [],
                )

            rescued: list[RescuedOutlookRule] = []
            for idx in range(1, int(rules.Count) + 1):
                try:
                    rule = rules.Item(idx)
                    rname = str(getattr(rule, "Name", f"Rule {idx}"))
                    if rname.startswith(MRS_PREFIX):
                        continue
                    enabled = bool(getattr(rule, "Enabled", True))
                    senders: list[str] = []
                    subject_terms: list[str] = []
                    broken = False
                    broken_reason = ""
                    target_hint = ""

                    try:
                        from_cond = rule.Conditions.From
                        if from_cond.Enabled:
                            for rec in from_cond.Recipients:
                                senders.append(str(getattr(rec, "Address", "") or getattr(rec, "Name", "")).lower())
                    except Exception:
                        pass
                    try:
                        addr_cond = rule.Conditions.SenderAddress
                        if addr_cond.Enabled and addr_cond.Address:
                            senders.extend([str(a).lower() for a in addr_cond.Address])
                    except Exception:
                        pass
                    try:
                        subj_cond = rule.Conditions.Subject
                        if subj_cond.Enabled and subj_cond.Text:
                            subject_terms.extend([str(t) for t in subj_cond.Text])
                    except Exception:
                        pass
                    try:
                        move_act = rule.Actions.MoveToFolder
                        if move_act.Enabled:
                            fld = move_act.Folder
                            if fld is None:
                                broken = True
                                broken_reason = "Thư mục đích không còn tồn tại (PST cũ đã tháo/hỏng)."
                            else:
                                target_hint = str(getattr(fld, "FolderPath", fld.Name)).lstrip("\\").replace("\\", "/")
                    except Exception as exc:
                        broken = True
                        broken_reason = f"Lỗi truy cập thư mục đích: {exc}"

                    suggested = target_hint
                    if "/" in target_hint:
                        # Strip leading store name segment so it becomes a clean YAML tree path
                        suggested = target_hint.split("/", 1)[1]

                    rescued.append(
                        RescuedOutlookRule(
                            name=rname,
                            enabled=enabled,
                            broken=broken,
                            broken_reason=broken_reason,
                            senders=sorted(set(s for s in senders if s)),
                            subject_terms=subject_terms,
                            target_folder_hint=target_hint,
                            suggested_folder_path=suggested or rname,
                        )
                    )
                except Exception:
                    continue

            return True, f"Found {len(rescued)} existing Outlook rule(s).", rescued

        return self._worker.submit(_run, timeout=30.0)
