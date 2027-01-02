"""Managed Outlook rules: meaning, state, preview/apply and safety (strict fake object model, no COM)."""

from __future__ import annotations

import copy
import json
from concurrent.futures import Future
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mail_rule_studio.api.outlook_rules_routes import register_outlook_rules_routes
from mail_rule_studio.connectors.base import OperationPendingError
from mail_rule_studio.connectors.outlook_com import OutlookCOMConnector
from mail_rule_studio.core import outlook_rules
from mail_rule_studio.core.conflict_detector import compile_native_rules_plan
from mail_rule_studio.core.models import MailMessage, StoreHealthInfo, StoreRef
from mail_rule_studio.core.outlook_rules import desired_rule, rule_matches_mail
from mail_rule_studio.core.rule_engine import match_mail
from mail_rule_studio.core.workspace import WorkspaceManager
from mail_rule_studio.core.yaml_store import parse_rules_yaml

# ---------------------------------------------------------------------------
# Strict fake of the documented object model: unknown members raise AttributeError
# ---------------------------------------------------------------------------


class Recipient:
    __slots__ = ("Address", "Name")

    def __init__(self, address: str) -> None:
        self.Address = self.Name = address


class Recipients:
    __slots__ = ("_items",)

    def __init__(self) -> None:
        self._items: list[Recipient] = []

    @property
    def Count(self) -> int:
        return len(self._items)

    def Add(self, address: str) -> Recipient:
        self._items.append(Recipient(address))
        return self._items[-1]

    def Item(self, index: int) -> Recipient:
        return self._items[index - 1]

    def ResolveAll(self) -> bool:
        return all("unresolvable" not in r.Address for r in self._items)


def _part(type_member: str, kind: int, value_member: str = "") -> Any:
    """A RuleCondition/RuleAction that has exactly the documented members."""
    stored = "_folder" if value_member == "Folder" else value_member
    members = [type_member, "_enabled", *([stored] if stored else [])]
    is_flag = type_member == "ActionType" and kind == 29
    if is_flag:
        members += ["_flag_to", "_interval"]

    class Part:
        __slots__ = tuple(members)

        @property
        def Enabled(self) -> bool:
            return self._enabled

        @Enabled.setter
        def Enabled(self, on: bool) -> None:
            if on and value_member and value_member not in ("Recipients", "Folder") and not getattr(self, value_member):
                raise RuntimeError("empty condition or action")
            self._enabled = on

        def __deepcopy__(self, memo: Any) -> Any:
            clone = type(self)()
            for m in members:
                # Folders are references into the PST, not part of the rule
                setattr(clone, m, getattr(self, m) if m == "_folder" else copy.deepcopy(getattr(self, m), memo))
            return clone

    if is_flag:

        def flag_property(name: str) -> property:
            def put(self: Any, value: Any) -> None:
                # Assumed to behave like Folder: ignored while the action is off
                if self._enabled:
                    setattr(self, name, value)

            return property(lambda self: getattr(self, name), put)

        Part.FlagTo, Part.MarkInterval = flag_property("_flag_to"), flag_property("_interval")  # type: ignore[attr-defined]

    if value_member == "Folder":

        class Ole:
            """Real Outlook silently ignores `action.Folder = x`; only a by-reference put on an enabled action works."""

            def __init__(self, action: Any) -> None:
                self.action = action

            def GetIDsOfNames(self, _lcid: int, name: str) -> int:
                assert name == "Folder"
                return 7

            def Invoke(self, dispid: int, _lcid: int, flags: int, _result: int, folder: Any) -> None:
                assert dispid == 7
                if flags & 8 and self.action._enabled:
                    self.action._folder = folder

        Part.Folder = property(lambda self: self._folder, lambda self, folder: None)  # type: ignore[attr-defined]
        Part._oleobj_ = property(Ole)  # type: ignore[attr-defined]

    part = Part()
    setattr(part, type_member, kind)
    part._enabled = False
    if value_member:
        setattr(part, stored, Recipients() if value_member == "Recipients" else None)
    if is_flag:
        part._flag_to, part._interval = "", 0
    return part


class _Collection:
    __slots__ = ()

    @property
    def Count(self) -> int:
        return len(self.__slots__)

    def Item(self, index: int) -> Any:
        return getattr(self, self.__slots__[index - 1])


class RuleConditions(_Collection):
    __slots__ = (
        "From", "Subject", "Body", "MessageHeader", "RecipientAddress", "SenderAddress", "HasAttachment", "Importance",
        "OnLocalMachine",
    )

    def __init__(self) -> None:
        for name, kind, value in (
            ("From", 1, "Recipients"), ("Subject", 2, "Text"), ("Body", 13, "Text"), ("MessageHeader", 15, "Text"),
            ("RecipientAddress", 16, "Address"), ("SenderAddress", 17, "Address"), ("HasAttachment", 20, ""),
            ("Importance", 6, ""), ("OnLocalMachine", 27, ""),
        ):
            setattr(self, name, _part("ConditionType", kind, value))


class RuleActions(_Collection):
    __slots__ = ("MoveToFolder", "CopyToFolder", "AssignToCategory", "MarkAsTask", "Stop", "Delete")

    def __init__(self) -> None:
        for name, kind, value in (
            ("MoveToFolder", 1, "Folder"), ("CopyToFolder", 5, "Folder"), ("AssignToCategory", 2, "Categories"),
            ("MarkAsTask", 29, ""), ("Stop", 21, ""), ("Delete", 3, ""),
        ):
            setattr(self, name, _part("ActionType", kind, value))


class Rule:
    __slots__ = ("Name", "_enabled", "Conditions", "Exceptions", "Actions", "_owner")

    def __init__(self, name: str) -> None:
        self.Name = name
        self._enabled = False
        self.Conditions, self.Exceptions, self.Actions = RuleConditions(), RuleConditions(), RuleActions()
        self._owner: Any = None

    def clone(self, owner: Any) -> "Rule":
        rule = Rule(self.Name)
        rule._enabled, rule._owner = self._enabled, owner
        for block in ("Conditions", "Exceptions", "Actions"):
            setattr(rule, block, copy.deepcopy(getattr(self, block)))
        return rule

    @property
    def Enabled(self) -> bool:
        return self._enabled

    @Enabled.setter
    def Enabled(self, on: bool) -> None:
        for action in (self.Actions.MoveToFolder, self.Actions.CopyToFolder):
            if on and action.Enabled and action.Folder is None:
                raise RuntimeError("One or more rules cannot be saved because of invalid actions or conditions.")
        self._enabled = on

    @property
    def ExecutionOrder(self) -> int:
        return self._owner._items.index(self) + 1

    @ExecutionOrder.setter
    def ExecutionOrder(self, position: int) -> None:
        items = self._owner._items
        items.remove(self)
        items.insert(position - 1, self)

    def Execute(self, progress: bool, folder: Any, subfolders: bool, option: int) -> None:
        self._owner._server.executed.append((self.Name, folder.Name))


class Rules:
    __slots__ = ("_items", "_server")

    def __init__(self, server: "Server") -> None:
        self._server = server
        self._items = [r.clone(self) for r in server.saved]

    @property
    def Count(self) -> int:
        return len(self._items)

    def Item(self, index: int) -> Rule:
        return self._items[index - 1]

    def Remove(self, index: int) -> None:
        assert isinstance(index, int)
        del self._items[index - 1]

    def Create(self, name: str, kind: int) -> Rule:
        assert kind == 0
        if self._server.fail_create and self._server.fail_create in name:
            raise RuntimeError("boom")
        rule = Rule(name)
        rule._owner = self
        if self._server.auto_part:
            block, member = self._server.auto_part
            getattr(getattr(rule, block), member).Enabled = True
        self._items.insert(0, rule)
        return rule

    def Save(self, show_progress: bool = False) -> None:
        if self._server.fail_save:
            raise RuntimeError("rules server unavailable")
        self._server.saved = self._items[:-1] if self._server.lose_rule else list(self._items)
        self._server.saves += 1


class Server:
    """Persistent rules of the default account."""

    def __init__(self) -> None:
        self.saved: list[Rule] = []
        self.saves = 0
        self.executed: list[tuple[str, str]] = []
        self.fail_create = ""
        # What Outlook switches on by itself in every new rule
        self.auto_part: tuple[str, str] | None = None
        self.fail_save = self.lose_rule = self.unsupported = False

    def GetRules(self) -> Rules:
        if self.unsupported:
            raise RuntimeError("not supported by this store")
        return Rules(self)

    def user_rule(self, name: str) -> None:
        rule = Rule(name)
        rule.Enabled = True
        self.saved.insert(0, rule)

    def rule(self, name: str) -> Rule:
        return next(r for r in self.saved if r.Name == name)

    def names(self) -> list[str]:
        return [r.Name for r in self.saved]


class Folders(list):
    def __init__(self, parent: Any) -> None:
        super().__init__()
        self._parent = parent

    def Add(self, name: str) -> "Folder":
        self.append(Folder(name, self._parent, self._parent.Store))
        return self[-1]


class Folder:
    Class = 2

    def __init__(self, name: str, parent: Any, store: "Store") -> None:
        self.Name, self.Parent, self.Store = name, parent, store
        self.Folders = Folders(self)


class Store:
    def __init__(self, name: str, path: str, inbox: str = "", server: Server | None = None) -> None:
        self.DisplayName, self.FilePath, self.StoreID = name, path, f"id-{name}"
        self._root = Folder(name, None, self)
        self._inbox = self._root.Folders.Add(inbox) if inbox else None
        self._server = server

    def GetRootFolder(self) -> Folder:
        return self._root

    def GetDefaultFolder(self, kind: int) -> Any:
        if self._inbox is None:
            raise RuntimeError("no inbox")
        return self._inbox

    def GetRules(self) -> Rules:
        assert self._server is not None
        return self._server.GetRules()


class Namespace:
    def __init__(self) -> None:
        self.server = Server()
        self.DefaultStore = Store("me@c.com", "C:\\me.ost", inbox="Hộp thư đến", server=self.server)
        self.Stores = [self.DefaultStore, Store("Work", "D:\\pst\\Work.pst"), Store("Work2", "D:\\pst\\Work2.pst")]
        self.items: dict[str, Any] = {}

    def GetItemFromID(self, entry_id: str, store_id: str = "") -> Any:
        return self.items[entry_id]


def make_connector() -> tuple[OutlookCOMConnector, Namespace]:
    conn, ns = OutlookCOMConnector(), Namespace()
    conn._worker.submit = lambda fn, timeout=30.0: fn(None, ns)  # type: ignore[method-assign]
    conn.get_status = lambda: {"connected": True, "primary_smtp": "me@c.com"}  # type: ignore[method-assign]
    return conn, ns


def make_ws(tmp_path: Path, yaml_text: str) -> tuple[WorkspaceManager, Namespace]:
    ws = WorkspaceManager(tmp_path / "data", mode="real")
    conn, ns = make_connector()
    ws._outlook = conn
    set_store(ws, "Work")
    ws.save_raw_personal_yaml(yaml_text)
    return ws, ns


def set_store(ws: WorkspaceManager, name: str) -> None:
    cfg = ws.storage_config
    cfg.store_policy.active_store = StoreRef(name=name, path=f"D:\\pst\\{name}.pst")
    ws.save_storage(cfg)


def apply(ws: WorkspaceManager) -> dict[str, Any]:
    return outlook_rules.apply_rules(ws, outlook_rules.get_preview(ws)["token"])


def states(ws: WorkspaceManager) -> dict[str, str]:
    return {f["folder_path"]: f["state"] for f in outlook_rules.get_status(ws)["folders"]}


def rules_yaml(**folders: str) -> str:
    return "tree:\n" + "".join(f"  {name}:\n    _rule: [{rules}]\n" for name, rules in folders.items())


AB = rules_yaml(A='"a@b.c"', B='"b@b.c"')

# ---------------------------------------------------------------------------
# Meaning
# ---------------------------------------------------------------------------

MEANING_YAML = """
variables:
  vendors: ["@siemens.com", "@rockwell.com"]
tree:
  Any:
    _priority: 1
    _rule:
      - any: [{from: "boss@c.com"}, {subject: "urgent"}]
  AllAny:
    _priority: 2
    _rule:
      - all: [{from_domain: "$vendors"}]
        any: [{subject: "quote"}, {body: "price"}]
        except: [{subject: "draft"}, {has_attachment: true}]
  Plain:
    _rule:
      - an@c.com
      - {from: "x@c.com", except: [{body: "secret"}]}
      - {to_cc: "team@c.com"}
      - {header: "List-Id: <dev"}
      - {has_attachment: true, subject: "report"}
"""


def _mail(sender: str = "nobody@z.com", subject: str = "", **kw: Any) -> MailMessage:
    return MailMessage(entry_id="1", sender_email=sender, subject=subject, **kw)


@pytest.mark.parametrize(
    "mail",
    [
        _mail("boss@c.com"),
        _mail(subject="URGENT help"),
        _mail("s@siemens.com", "Quote 1"),
        _mail("s@siemens.com", "Hi", body_text="the PRICE is"),
        _mail("s@siemens.com", "Quote draft"),
        _mail("s@siemens.com", "Quote 1", has_attachment=True),
        _mail("s@siemens.com", "Hi"),
        _mail("s@other.com", "Quote 1"),
        _mail("an@c.com"),
        _mail("tuan@c.com"),
        _mail("x@c.com", body_text="hello"),
        _mail("x@c.com", body_text="top secret"),
        _mail(cc=["team@c.com"]),
        _mail(headers={"List-Id": "<dev.c.com>"}),
        _mail(subject="report", has_attachment=True),
        _mail(subject="report"),
    ],
)
def test_compiled_rules_file_mail_like_the_rule_engine(mail: MailMessage) -> None:
    doc = parse_rules_yaml(MEANING_YAML)
    plan = compile_native_rules_plan(doc)
    assert plan["runner_only_rules"] == []
    winner = next(
        (c["folder_path"] for c in plan["compiled_rules"] if rule_matches_mail(desired_rule(c, 1, "W", "", ""), mail)),
        None,
    )
    hits = match_mail(doc, mail)
    assert winner == (hits[0].folder_path if hits else None)


@pytest.mark.parametrize(
    ("rule", "reason"),
    [
        ('{regex: "a.b"}', "regular expressions"),
        ('{attachment_ext: [".pdf"]}', "file types"),
        ("{has_attachment: false}", "no attachment"),
        ('{to: "a@b.c"}', "to_cc"),
        ('{header: {X-Id: "1"}}', "one named header"),
        ('{all: [{subject: "a"}, {subject: "b"}]}', "become OR"),
        ('{all: [{subject: "a"}], any: [{subject: "b"}, {body: "c"}]}', "become OR"),
        ('{from: "a@b.c", except: [{regex: "x"}]}', "Exception:"),
        ('{all: [{field: subject, op: starts_with, value: "a"}]}', "starts_with"),
        ('{all: [{field: subject, op: contains, value: "a", case_sensitive: true}]}', "upper/lower"),
        ('{subject: ["a", ""]}', "empty value"),
        ('{from: ["@b.c"]}', "from_domain"),
        ("Nguyen Van A", "display names"),
    ],
)
def test_rules_outlook_cannot_express_are_reported_with_a_reason(rule: str, reason: str) -> None:
    plan = compile_native_rules_plan(parse_rules_yaml(f"tree:\n  A:\n    _rule:\n      - {rule}\n"))
    assert plan["compiled_rules"] == []
    assert reason in plan["runner_only_rules"][0]["reason"]


@pytest.mark.parametrize(
    ("actions", "ok"),
    [
        ("mark_read: true", False),
        ("copy_instead: true, flag: true", False),
        ("copy_instead: true", True),
        ('category: "Red", flag: true', True),
    ],
)
def test_actions_outlook_cannot_create_make_the_rule_unsupported(actions: str, ok: bool) -> None:
    plan = compile_native_rules_plan(
        parse_rules_yaml(f'tree:\n  A:\n    _actions: {{{actions}}}\n    _rule: ["a@b.c"]\n')
    )
    assert bool(plan["compiled_rules"]) is ok


def test_rules_with_different_exceptions_are_not_merged() -> None:
    doc = parse_rules_yaml(
        'tree:\n  A:\n    _rule:\n      - a@b.c\n      - b@b.c\n'
        '      - {from: "c@b.c", except: [{subject: "x"}]}\n      - {from: "d@b.c", except: [{subject: "X"}]}\n'
    )
    compiled = compile_native_rules_plan(doc)["compiled_rules"]
    assert [c["senders"] for c in compiled] == [["a@b.c", "b@b.c"], ["c@b.c", "d@b.c"]]


def test_long_names_stay_unique_and_keep_the_prefix() -> None:
    long = "x" * 150
    doc = parse_rules_yaml(rules_yaml(**{f"{long}1": '"a@b.c"', f"{long}2": '"b@b.c"'}))
    names = [c["rule_name"] for c in compile_native_rules_plan(doc)["compiled_rules"]]
    assert len({n.lower() for n in names}) == 2
    assert all(n.startswith("[MRS:") and len(n) <= 120 for n in names)

    same_label = '{label: Q, from: "a@b.c", subject: "1"}, {label: Q, from: "a@b.c", subject: "2"}'
    names = [
        c["rule_name"] for c in compile_native_rules_plan(parse_rules_yaml(rules_yaml(A=same_label)))["compiled_rules"]
    ]
    assert names == ["[MRS:A] Q", "[MRS:A] Q (2)"]


# ---------------------------------------------------------------------------
# Writing to Outlook
# ---------------------------------------------------------------------------


def test_apply_writes_conditions_exceptions_and_actions(tmp_path: Path) -> None:
    ws, ns = make_ws(
        tmp_path,
        """
tree:
  A:
    _actions: {category: "Red", flag: true}
    _rule:
      - {from: "a@b.c", subject: ["x", "y"], except: [{body: "no"}, {to_cc: "t@b.c"}]}
  B:
    _actions: {copy_instead: true}
    _rule: ["@b.c"]
""",
    )
    assert apply(ws)["ok"]
    a, b = ns.server.rule("[MRS:A]"), ns.server.rule("[MRS:B]")
    assert a.Conditions.From.Recipients.Item(1).Address == "a@b.c" and a.Conditions.From.Enabled
    assert a.Conditions.Subject.Text == ["x", "y"]
    assert a.Exceptions.Body.Text == ["no"] and a.Exceptions.RecipientAddress.Enabled
    assert a.Actions.MoveToFolder.Folder.Name == "A" and a.Actions.Stop.Enabled and a.Enabled
    assert a.Actions.AssignToCategory.Categories == ["Red"]
    assert (a.Actions.MarkAsTask.MarkInterval, a.Actions.MarkAsTask.FlagTo) == (4, "Follow up")
    assert b.Actions.CopyToFolder.Enabled and not b.Actions.MoveToFolder.Enabled
    assert b.Conditions.SenderAddress.Address == ["@b.c"]


def test_rejected_rule_names_the_step_and_shows_outlooks_own_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class ComError(Exception):
        excepinfo = (4096, "Microsoft Outlook", "Invalid conditions.", None, 0, -2147352567)

    def refuse(self: Rule, on: bool) -> None:
        raise ComError(-2147352567, "Exception occurred.")

    ws, ns = make_ws(tmp_path, rules_yaml(A='"a@b.c"'))
    monkeypatch.setattr(Rule, "Enabled", property(lambda self: False, refuse))
    res = apply(ws)
    assert res["errors"] == ["[MRS:A]: turn the rule on: Invalid conditions."]
    assert ns.server.saves == 0


def test_rules_never_go_to_a_mailbox_when_the_pst_cannot_be_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, ns = make_ws(tmp_path, AB)
    assert "Target: 'Work' (D:\\pst\\Work.pst)" in apply(ws)["message"]
    saves = ns.server.saves

    def blocked(name: str, path: str) -> Any:
        raise RuntimeError("blocked by policy")

    monkeypatch.setattr(ws.get_connector(), "create_and_mount_store", blocked)
    cfg = ws.storage_config
    cfg.store_policy.base_dir = str(tmp_path)
    cfg.store_policy.active_store = StoreRef(name="me@c.com", path="C:\\me.ost")
    ws.save_storage(cfg)
    assert "blocked by policy" in outlook_rules.get_preview(ws)["warnings"][0]
    res = apply(ws)
    assert not res["ok"] and "blocked by policy" in res["message"] and ns.server.saves == saves


def test_parts_outlook_adds_by_itself_are_accepted_and_named(tmp_path: Path) -> None:
    ws, ns = make_ws(tmp_path, AB)
    ns.server.auto_part = ("Conditions", "Importance")
    res = apply(ws)
    assert res["ok"] and "by itself: condition 6 (importance)" in res["message"]
    assert states(ws) == {"A": "applied", "B": "applied"}
    assert outlook_rules.get_preview(ws)["changes"] == []
    # A later change by hand is still noticed
    ns.server.rule("[MRS:A]").Actions.Delete.Enabled = True
    assert states(ws)["A"] == "modified"
    details = outlook_rules.get_preview(ws)["changes"][0]["details"]
    assert any("action 3 (delete)" in d for d in details)


def test_risky_action_is_never_accepted(tmp_path: Path) -> None:
    ws, ns = make_ws(tmp_path, rules_yaml(A='"a@b.c"'))
    ns.server.auto_part = ("Actions", "Delete")
    assert apply(ws)["errors"] == ["[MRS:A]: Outlook added action 3 (delete)"]
    assert ns.server.saves == 0


def test_folder_outlook_never_accepts_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, ns = make_ws(tmp_path, rules_yaml(A='"a@b.c"'))
    monkeypatch.setattr("mail_rule_studio.connectors.outlook_rules.DISPATCH_PROPERTYPUTREF", 0)
    errors = apply(ws)["errors"]
    assert len(errors) == 1 and "target folder 'Work/A'" in errors[0] and "did not accept" in errors[0]
    assert ns.server.saves == 0


def test_mailbox_as_target_is_pointed_out_and_never_chosen_automatically(tmp_path: Path) -> None:
    ws, ns = make_ws(tmp_path, rules_yaml(A='"a@b.c"'))
    assert not any("not a PST" in w for w in outlook_rules.get_preview(ws)["warnings"])
    cfg = ws.storage_config
    cfg.store_policy.auto_create_pst = False
    cfg.store_policy.active_store = StoreRef(name="me@c.com", path="C:\\me.ost")
    ws.save_storage(cfg)
    assert any("'me@c.com' is a mailbox, not a PST" in w for w in outlook_rules.get_preview(ws)["warnings"])

    cfg.store_policy.active_store = None
    ws.save_storage(cfg)
    mailbox = StoreHealthInfo(name="me@c.com", file_path="C:\\me.ost", store_type="imap", is_default=True)
    ws._auto_discover_real_outlook_defaults(status={"connected": True}, live_stores=[mailbox], live_sources=[])
    assert ws.storage_config.store_policy.active_store is None
    assert "No active PST" in apply(ws)["message"]
    assert [f.Name for f in ns.DefaultStore.GetRootFolder().Folders] == ["Hộp thư đến"]


def test_apply_is_idempotent_and_keeps_the_users_own_rules(tmp_path: Path) -> None:
    ws, ns = make_ws(tmp_path, AB)
    for name in ("mine 2", "twin", "twin", "mine 1"):
        ns.server.user_rule(name)
    own = ns.server.names()
    for _ in range(3):
        assert apply(ws)["applied"] == 2
        assert ns.server.names() == ["[MRS:A]", "[MRS:B]", *own]
    assert outlook_rules.get_preview(ws)["changes"] == []
    shown = json.dumps([outlook_rules.get_status(ws), outlook_rules.get_preview(ws)])
    assert "mine" not in shown and "twin" not in shown

    # A rule the user adds later goes on top; the app says that applying moves its rules up
    ns.server.user_rule("mine 0")
    assert states(ws) == {"A": "applied", "B": "applied"}
    assert any("above your own" in w for w in outlook_rules.get_preview(ws)["warnings"])


@pytest.mark.parametrize("failure", ["create", "save", "resolve", "store"])
def test_failed_apply_leaves_the_old_rules_alone(tmp_path: Path, failure: str) -> None:
    ws, ns = make_ws(tmp_path, AB)
    ns.server.user_rule("mine")
    assert apply(ws)["ok"]
    before, saves = ns.server.names(), ns.server.saves
    ws.save_raw_personal_yaml(rules_yaml(A='"a@b.c"', C='"unresolvable@b.c"' if failure == "resolve" else '"c@b.c"'))
    token = outlook_rules.get_preview(ws)["token"]
    if failure == "create":
        ns.server.fail_create = "C]"
    elif failure == "save":
        ns.server.fail_save = True
    elif failure == "store":
        # Closed between the preview and the write
        ws.ensure_active_store_attached = lambda: ns.Stores.pop(1) and None  # type: ignore[method-assign]
    res = outlook_rules.apply_rules(ws, token)
    assert not res["ok"] and res["errors"] and res["applied"] == 0
    assert (ns.server.names(), ns.server.saves) == (before, saves)
    assert states(ws)["C"] == "pending"


def test_apply_reports_rules_outlook_did_not_keep(tmp_path: Path) -> None:
    ws, ns = make_ws(tmp_path, AB)
    ns.server.lose_rule = True
    res = apply(ws)
    assert not res["ok"] and "did not keep" in res["message"]
    assert states(ws) == {"A": "applied", "B": "pending"}


def test_apply_finishing_after_a_timeout_is_still_remembered(tmp_path: Path) -> None:
    ws, ns = make_ws(tmp_path, AB)
    conn = ws.get_connector()
    real, pending = conn.apply_managed_rules, Future()

    def slow(*args: Any) -> Any:
        slow.args = args  # type: ignore[attr-defined]
        raise OperationPendingError(pending)

    conn.apply_managed_rules = slow  # type: ignore[method-assign]
    assert not apply(ws)["ok"]
    assert not (ws.data_dir / outlook_rules.STATE_FILE).exists()
    pending.set_result(real(*slow.args))  # type: ignore[attr-defined]
    assert (ws.data_dir / outlook_rules.STATE_FILE).exists()


# ---------------------------------------------------------------------------
# State and preview
# ---------------------------------------------------------------------------


def test_folder_states(tmp_path: Path) -> None:
    ws, ns = make_ws(tmp_path, rules_yaml(A='"a@b.c"', B='"b@b.c"', R='{regex: "x"}', E="", M='"m@b.c", {regex: "y"}'))
    initial = {"A": "pending", "B": "pending", "R": "unsupported", "E": "empty", "M": "pending"}
    assert states(ws) == initial
    assert apply(ws)["ok"]
    status = outlook_rules.get_status(ws)
    assert status["counts"] == {"applied": 3, "pending": 0, "modified": 0, "unsupported": 1}
    assert status["folders"][4]["unsupported"][0]["rule_label"]

    ns.server.rule("[MRS:A]").Enabled = False
    assert states(ws)["A"] == "modified"
    ns.server.rule("[MRS:A]").Enabled = True
    ns.server.rule("[MRS:A]").Conditions.Importance.Enabled = True
    assert states(ws)["A"] == "modified"
    ns.server.rule("[MRS:A]").Conditions.Importance.Enabled = False
    # Outlook marks client-side rules by itself: not an edit
    ns.server.rule("[MRS:A]").Conditions.OnLocalMachine.Enabled = True
    assert states(ws)["A"] == "applied"

    ns.server.saved = [r for r in ns.server.saved if r.Name != "[MRS:B]"]
    assert states(ws)["B"] == "modified"
    change = outlook_rules.get_preview(ws)["changes"][0]
    assert change["action"] == "add" and "deleted in Outlook" in change["details"][0]


def test_preview_lists_add_update_remove_and_reorder(tmp_path: Path) -> None:
    ws, ns = make_ws(tmp_path, rules_yaml(A='"a@b.c"', B='"b@b.c"', C='"c@b.c"', D='"d@b.c"'))
    assert apply(ws)["ok"]
    ws.save_raw_personal_yaml(
        'tree:\n  A:\n    _rule: ["a@b.c", "a2@b.c"]\n  B:\n    _rule: ["b@b.c"]\n'
        '  D:\n    _priority: 1\n    _rule: ["d@b.c"]\n  N:\n    _rule: ["n@b.c"]\n'
    )
    assert states(ws) == {"A": "pending", "B": "applied", "D": "pending", "N": "pending"}
    assert outlook_rules.get_status(ws)["stale_rules"] == ["[MRS:C]"]
    changes = outlook_rules.get_preview(ws)["changes"]
    assert {(c["action"], c["folder_path"]) for c in changes} == {
        ("reorder", "D"), ("update", "A"), ("add", "N"), ("remove", "C"),
    }
    assert next(c for c in changes if c["action"] == "update")["details"] == ["Sender: + a2@b.c"]
    res = apply(ws)
    assert (res["applied"], res["removed"]) == (4, 1)
    assert ns.server.names() == ["[MRS:D]", "[MRS:A]", "[MRS:B]", "[MRS:N]"]


def test_changed_active_store_is_detected(tmp_path: Path) -> None:
    ws, ns = make_ws(tmp_path, AB)
    assert not outlook_rules.get_status(ws)["target_store_changed"]
    assert apply(ws)["ok"]
    assert not outlook_rules.get_status(ws)["target_store_changed"]
    set_store(ws, "Work2")
    status = outlook_rules.get_status(ws)
    assert status["target_store_changed"] and status["counts"]["pending"] == 2
    # Also when the old PST is no longer open and the rules lost their folder
    for rule in ns.server.saved:
        rule.Actions.MoveToFolder.Folder = None
    status = outlook_rules.get_status(ws)
    assert status["target_store_changed"] and status["counts"]["pending"] == 2
    assert apply(ws)["ok"]
    assert ns.server.rule("[MRS:A]").Actions.MoveToFolder.Folder.Store.DisplayName == "Work2"


@pytest.mark.parametrize("change", ["yaml", "outlook"])
def test_apply_needs_a_current_preview(tmp_path: Path, change: str) -> None:
    ws, ns = make_ws(tmp_path, AB)
    assert apply(ws)["ok"]
    token = outlook_rules.get_preview(ws)["token"]
    if change == "yaml":
        ws.save_raw_personal_yaml(rules_yaml(A='"z@b.c"'))
    else:
        ns.server.rule("[MRS:A]").Enabled = False
    with pytest.raises(outlook_rules.StalePreviewError):
        outlook_rules.apply_rules(ws, token)


def test_backups_hold_the_previous_rules_and_are_limited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(outlook_rules, "MAX_BACKUPS", 2)
    ws, _ = make_ws(tmp_path, AB)
    files = [apply(ws)["backup_file"] for _ in range(3)]
    assert sorted(str(p) for p in (ws.data_dir / "rule-backups").glob("*.json")) == files[1:]
    assert [r["name"] for r in json.loads(Path(files[2]).read_text(encoding="utf-8"))] == ["[MRS:A]", "[MRS:B]"]


def test_invalid_yaml_rule_is_reported(tmp_path: Path) -> None:
    ws, _ = make_ws(tmp_path, AB)
    ws.personal_rules_path.write_text(rules_yaml(A='{from: "a@b.c", subjct: "x"}'), encoding="utf-8")
    folder = outlook_rules.get_status(ws)["folders"][0]
    assert folder["state"] == "unsupported" and "invalid" in folder["unsupported"][0]["reason"]


# ---------------------------------------------------------------------------
# Run now, old sync path, connector fixes used by other features
# ---------------------------------------------------------------------------


def test_run_now_uses_only_managed_rules(tmp_path: Path) -> None:
    ws, ns = make_ws(tmp_path, AB)
    ns.server.user_rule("mine")
    apply(ws)
    with pytest.raises(ValueError):
        outlook_rules.run_rules_now(ws, ["mine"])
    res = outlook_rules.run_rules_now(ws, [])
    assert res["ok"] and res["executed"] == ["[MRS:A]", "[MRS:B]"]
    assert ns.server.executed == [("[MRS:A]", "Hộp thư đến"), ("[MRS:B]", "Hộp thư đến")]
    assert outlook_rules.run_rules_now(ws, ["[MRS:gone]"])["errors"]


def test_run_now_can_be_stopped_and_shows_progress(tmp_path: Path) -> None:
    ws, ns = make_ws(tmp_path, AB)
    apply(ws)
    conn = ws.get_connector()
    submit, seen = conn._worker.submit, []

    def watch(fn: Any, timeout: float = 30.0) -> Any:
        result = submit(fn, timeout)
        if conn.rules_progress:
            seen.append((conn.rules_progress["done"], conn.rules_progress["total"], ws.rules_running))
            conn.rules_stop = True
        return result

    conn._worker.submit = watch
    res = outlook_rules.run_rules_now(ws, [])
    assert res["stopped"] and res["ok"] and res["executed"] == ["[MRS:A]"]
    assert seen == [(0, 2, True)]
    assert conn.rules_progress is None and not ws.rules_running
    conn._worker.submit = submit
    assert outlook_rules.run_rules_now(ws, [])["executed"] == ["[MRS:A]", "[MRS:B]"]  # the stop is not remembered


def _undo(old_store_id: str, old_path: str) -> tuple[bool, Any, Namespace]:
    conn, ns = make_connector()
    moved: list[Any] = []
    ns.items["m"] = type("Item", (), {"Move": lambda self, dest: moved.append(dest)})()
    return conn.undo_move("m", "", old_store_id, old_path), moved, ns


def test_undo_never_uses_another_store() -> None:
    ok, moved, _ = _undo("id-closed", "Inbox")
    assert ok is False and moved == []


@pytest.mark.parametrize("path", ["Inbox", "Hộp thư đến", "hộp thư đến/"])
def test_undo_reaches_a_localised_inbox(path: str) -> None:
    ok, moved, ns = _undo("id-me@c.com", path)
    assert ok and moved == [ns.DefaultStore._inbox]
    assert len(ns.DefaultStore.GetRootFolder().Folders) == 1


def test_folder_names_with_slashes_are_created_and_found_unescaped(tmp_path: Path) -> None:
    ws, ns = make_ws(tmp_path, rules_yaml(**{"Q%2FA": '"a@b.c"'}))
    work = ns.Stores[1].GetRootFolder()
    for _ in range(2):
        assert apply(ws)["ok"]
        assert [f.Name for f in work.Folders] == ["Q/A"]
    assert states(ws) == {"Q%2FA": "applied"}
    conn = ws.get_connector()
    assert conn.ensure_folder_path("Work", "Q%2FA/R%5CD") == "Q%2FA/R%5CD"
    assert [f.Name for f in work.Folders[0].Folders] == ["R\\D"]
    assert conn.list_store_folder_tree("Work") == ["Q%2FA", "Q%2FA/R%5CD"]


@pytest.mark.parametrize("exists", [True, False])
def test_only_a_new_pst_gets_the_display_name(tmp_path: Path, exists: bool) -> None:
    conn, ns = make_connector()
    path = tmp_path / "Old.pst"
    if exists:
        path.write_bytes(b"x")

    class Opened(Store):
        @property
        def DisplayName(self) -> str:
            return self._root.Name

        @DisplayName.setter
        def DisplayName(self, value: str) -> None:
            pass

        @property
        def PropertyAccessor(self) -> Any:
            return self

        def SetProperty(self, tag: str, value: str) -> None:
            assert tag.endswith("0x3001001F")
            self._root.Name = value

    ns.AddStoreEx = lambda p, kind: ns.Stores.append(Opened("Original", p))  # type: ignore[attr-defined]
    assert conn.create_and_mount_store("New name", str(path)).name == ("Original" if exists else "New name")


# ---------------------------------------------------------------------------
# HTTP API
# ---------------------------------------------------------------------------


def _client(ws: WorkspaceManager) -> TestClient:
    app = FastAPI()
    register_outlook_rules_routes(app, ws)
    return TestClient(app)


def test_api_flow_on_the_sandbox(tmp_path: Path) -> None:
    ws = WorkspaceManager(tmp_path / "data", mode="demo")
    client = _client(ws)
    status = client.get("/api/outlook-rules/status").json()
    assert status["supported"] and status["counts"]["pending"] > 0 and status["counts"]["unsupported"] > 0

    preview = client.post("/api/outlook-rules/preview").json()
    assert {c["action"] for c in preview["changes"]} == {"add"} and preview["unsupported"]
    assert client.post("/api/outlook-rules/apply", json={"token": "old"}).status_code == 409
    res = client.post("/api/outlook-rules/apply", json={"token": preview["token"]}).json()
    assert res["ok"] and Path(res["backup_file"]).exists()
    status = client.get("/api/outlook-rules/status").json()
    assert status["counts"]["pending"] == 0 and status["counts"]["applied"] > 0
    assert client.post("/api/outlook-rules/preview").json()["changes"] == []

    inbox = len(ws._sandbox.fetch_mails(limit=1000))
    run = client.post("/api/outlook-rules/run-now", json={}).json()
    assert run["ok"] and len(ws._sandbox.fetch_mails(limit=1000)) < inbox
    assert client.get("/api/outlook-rules/capabilities").json()["not_supported"]


def test_api_reports_accounts_without_rules(tmp_path: Path) -> None:
    ws, ns = make_ws(tmp_path, AB)
    ns.server.unsupported = True
    client = _client(ws)
    status = client.get("/api/outlook-rules/status")
    assert status.status_code == 200 and status.json()["supported"] is False and status.json()["message"]
    assert client.post("/api/outlook-rules/preview").json()["supported"] is False
    assert client.post("/api/outlook-rules/apply", json={"token": "x"}).json()["ok"] is False
    assert client.post("/api/outlook-rules/run-now", json={}).json()["ok"] is False
