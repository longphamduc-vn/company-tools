"""Outlook COM part of rule management: read, replace, run and inspect rules of the default account.

Uses only members documented in the Outlook object model. Managed rules are the ones named `[MRS:...]`.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

from ..core.conflict_detector import OUTLOOK_CONDITIONS
from ..core.outlook_rules import (
    MRS_PREFIX,
    RulesNotSupportedError,
    desired_rule,
    empty_conditions,
    failed_apply,
    verify_rule,
)
from .base import OperationPendingError
from .outlook_year_split import FolderFinder, escape_folder_name

DISPATCH_PROPERTYPUT = 4
DISPATCH_PROPERTYPUTREF = 8
OL_RULE_RECEIVE = 0
OL_FOLDER_CLASS = 2
OL_MARK_NO_DATE = 4
OL_RULE_EXECUTE_ALL_MESSAGES = 0
PR_SMTP_ADDRESS = "http://schemas.microsoft.com/mapi/proptag/0x39FE001E"

# olRuleConditionType values this app writes: From, Subject, Body, MessageHeader, RecipientAddress, SenderAddress,
# HasAttachment. 27/28 (local/other machine) are set by Outlook itself on client-side rules.
KNOWN_CONDITION_TYPES = {1, 2, 13, 15, 16, 17, 20, 27, 28}
# olRuleActionType values this app writes: MoveToFolder, AssignToCategory, CopyToFolder, Stop, MarkAsTask.
# MarkAsTask is documented as 41, but Outlook reports 29.
KNOWN_ACTION_TYPES = {1, 2, 5, 21, 29, 41}

# Names for messages, from olRuleConditionType and olRuleActionType
CONDITION_NAMES = {
    0: "unknown", 3: "account", 4: "only to me", 5: "to", 6: "importance", 7: "sensitivity", 8: "flagged", 9: "cc",
    10: "to or cc", 11: "not to me", 12: "sent to", 14: "body or subject", 18: "category", 19: "out of office",
    21: "size", 22: "date range", 23: "form", 24: "property", 25: "sender in address book", 26: "meeting invitation",
    29: "any category", 30: "RSS feed", 31: "any RSS feed",
}
ACTION_NAMES = {
    0: "unknown", 3: "delete", 4: "delete permanently", 6: "forward", 7: "forward as attachment", 8: "redirect",
    9: "server reply", 10: "reply with template", 11: "flag for action", 12: "flag color", 13: "clear flag",
    14: "importance", 15: "sensitivity", 16: "print", 17: "play sound", 18: "start application", 19: "mark as read",
    20: "run script", 22: "custom action", 23: "new item alert", 24: "desktop alert", 25: "notify when read",
    26: "notify when delivered", 27: "cc message", 28: "defer", 30: "clear categories",
}
# Never acceptable in a rule of this app, whoever added them
_RISKY_LABELS = {f"action {t} ({ACTION_NAMES[t]})" for t in (3, 4, 6, 7, 8, 9, 10, 16, 18, 20, 22)}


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
    return values, [f"condition {t} ({CONDITION_NAMES.get(t, 'unnamed')})" for t in other]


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
            *(f"action {t} ({ACTION_NAMES.get(t, 'unnamed')})" for t in _unknown_types(actions, "ActionType", KNOWN_ACTION_TYPES)),
        ]
    except Exception as exc:
        # One damaged rule must not hide the others
        result["broken"] = str(exc)
    return result


def _error_text(exc: Exception) -> str:
    """Outlook's own sentence instead of the raw COM error tuple."""
    info = getattr(exc, "excepinfo", None)
    return str(info[2]).strip() if info and len(info) > 2 and info[2] else str(exc)


@contextmanager
def _step(label: str) -> Iterator[None]:
    """Say which part of a rule Outlook rejected; its own message never does."""
    try:
        yield
    except Exception as exc:
        raise ValueError(f"{label}: {_error_text(exc)}") from exc


def _write_conditions(block: Any, values: dict[str, Any], label: str) -> None:
    # Value first, then Enabled: Outlook rejects enabling an empty condition
    for key, member in OUTLOOK_CONDITIONS.items():
        if not values[key]:
            continue
        with _step(f"{label} '{key}' ({', '.join(values[key][:3])})"):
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
        with _step(f"{label} 'has_attachment'"):
            block.HasAttachment.Enabled = True


def _assign_folder(action: Any, folder: Any) -> None:
    """Set the target folder the way VBScript's `Set` does.

    pywin32 assigns with a plain property put, which Outlook accepts without an error and then ignores.
    The action must already be enabled, otherwise Outlook ignores the folder too.
    """
    problems: list[str] = []
    ole = action._oleobj_
    dispid = ole.GetIDsOfNames(0, "Folder")
    for flags in (DISPATCH_PROPERTYPUTREF, DISPATCH_PROPERTYPUTREF | DISPATCH_PROPERTYPUT, DISPATCH_PROPERTYPUT):
        try:
            ole.Invoke(dispid, 0, flags, 0, getattr(folder, "_oleobj_", folder))
        except Exception as exc:
            problems.append(f"put {flags}: {_error_text(exc)}")
            continue
        if action.Folder is not None:
            return
        problems.append(f"put {flags}: ignored")
    raise ValueError(f"Outlook did not accept this folder ({'; '.join(problems)})")


def _create_rule(rules: Any, wanted: dict[str, Any], folder: Any) -> Any:
    conditions = wanted["conditions"]
    if not any(conditions.values()):
        raise ValueError("rule has no condition and would match every mail")
    with _step("create the rule"):
        rule = rules.Create(wanted["name"], OL_RULE_RECEIVE)
    _write_conditions(rule.Conditions, conditions, "condition")
    _write_conditions(rule.Exceptions, wanted["exceptions"], "exception")

    actions = wanted["actions"]
    for key, member in (("move_to", "MoveToFolder"), ("copy_to", "CopyToFolder")):
        if actions[key]:
            with _step(f"target folder '{actions[key]['store']}/{actions[key]['path']}'"):
                action = getattr(rule.Actions, member)
                action.Enabled = True
                _assign_folder(action, folder)
    if actions["categories"]:
        with _step("category"):
            category = rule.Actions.AssignToCategory
            category.Categories = actions["categories"]
            category.Enabled = True
    if actions["flag"]:
        with _step("flag"):
            task = rule.Actions.MarkAsTask
            # Enabled first, like the folder: values set while it is off leave a rule marked "(Error)"
            task.Enabled = True
            task.MarkInterval = OL_MARK_NO_DATE
            task.FlagTo = "Follow up"
            if int(task.MarkInterval) != OL_MARK_NO_DATE or not task.FlagTo:
                raise ValueError("Outlook did not accept the flag settings")
    with _step("stop processing"):
        rule.Actions.Stop.Enabled = True
    with _step("turn the rule on"):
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
    errors: list[str] = []
    for want, have in zip(wanted, found):
        # Nobody else has touched a rule created moments ago, so extra parts come from Outlook itself
        risky = [o for o in have["other"] if o in _RISKY_LABELS]
        diff = verify_rule({**want, "other": have["other"]}, have)
        if risky:
            diff.append(f"Outlook added {', '.join(risky)}")
        if diff:
            errors.append(f"{want['name']}: {'; '.join(diff)}")
    return errors


class OutlookRulesMixin:
    """Needs `_worker`, `_find_store`, `_find_folder` and `_open_folder` from the COM connector."""

    _worker: Any
    rules_progress: Any = None
    rules_stop: bool = False

    def read_managed_rules(self) -> list[dict[str, Any]]:
        return self._worker.submit(lambda app, ns: _read_managed(_get_rules(ns)), timeout=self._status_timeout(60.0))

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
                finder = FolderFinder(store.GetRootFolder()) if store is not None else None
                for order, item in enumerate(compiled, start=1):
                    rule = desired_rule(
                        item, order, str(store.DisplayName), _store_path(store), root_subfolder
                    )
                    target = rule["actions"]["move_to"] or rule["actions"]["copy_to"]
                    wanted.append(rule)
                    folders.append(finder.find_or_create(target["path"]) if target and finder else None)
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
                self.rules_progress = {"done": len(wanted) - 1 - i, "total": len(wanted), "rule": wanted[i]["name"]}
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
                return failed_apply([f"Outlook refused to save the rules: {_error_text(exc)}"], [])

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

        self.rules_progress = None
        try:
            return self._worker.submit(_run, timeout=180.0)
        finally:
            self.rules_progress = None

    def run_managed_rules(self, rule_names: list[str], store_name: str, folder_path: str) -> dict[str, Any]:
        existing = self._worker.submit(
            lambda app, ns: [(r["name"], r["enabled"]) for r in _read_managed(_get_rules(ns))], timeout=60.0
        )
        known = {name for name, _ in existing}
        errors = [f"{name}: not found in Outlook" for name in rule_names if name not in known]
        # Always in Outlook's own order, so the first matching rule wins
        todo = [name for name, enabled in existing if (name in rule_names if rule_names else enabled)]
        executed: list[str] = []
        # Reading all rules again for each one takes longer than running it
        loaded: dict[str, Any] = {}

        for number, name in enumerate(todo):
            if self.rules_stop:
                break
            self.rules_progress = {"done": number, "total": len(todo), "rule": name}

            def _run(app: Any, ns: Any, name: str = name) -> None:
                store = self._find_store(ns, store_name) if store_name else ns.DefaultStore  # type: ignore[attr-defined]
                folder = self._open_folder(store, folder_path or "Inbox")  # type: ignore[attr-defined]
                if not loaded:
                    rules = _get_rules(ns)
                    loaded.update(rules=rules, names=_rule_names(rules))
                position = loaded["names"].index(name) + 1
                loaded["rules"].Item(position).Execute(False, folder, False, OL_RULE_EXECUTE_ALL_MESSAGES)

            try:
                self._worker.submit(_run, timeout=300.0)
                executed.append(name)
            except OperationPendingError:
                errors.append(f"{name}: Outlook is still running this rule; the remaining rules were not started.")
                break
            except Exception as exc:
                loaded.clear()  # Outlook may have been restarted
                errors.append(f"{name}: {exc}")
        stopped = self.rules_stop and len(executed) + len(errors) < len(todo)
        return {"executed": executed, "errors": errors, "stopped": stopped}
