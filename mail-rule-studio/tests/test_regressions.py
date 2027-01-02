"""Regression tests for mail-routing, undo and config-safety bugs (fake Outlook only, no COM)."""

from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mail_rule_studio.connectors.base import OperationPendingError
from mail_rule_studio.connectors.outlook_com import OutlookCOMConnector, _folder_path_in_store, _OutlookSTAWorker
from mail_rule_studio.connectors.sandbox import SandboxConnector
from mail_rule_studio.core.audit_log import AuditLogStore
from mail_rule_studio.core.conflict_detector import compile_native_rules_plan
from mail_rule_studio.core.models import ActionConfig, MailMessage, StoreHealthInfo, StoreRef, TeamSource
from mail_rule_studio.core.workspace import WorkspaceManager
from mail_rule_studio.core.yaml_store import find_node, parse_rules_yaml

INBOX = StoreHealthInfo(name="me@c.com", file_path="C:\\me.ost", store_type="imap", is_default=True)
PST = StoreHealthInfo(name="Work", file_path="D:\\none\\Work.pst", store_type="pst")
RULE_A = 'tree:\n  A:\n    _rule: ["x@c.com"]\n'


class FakeOutlook(SandboxConnector):
    """Mimics the real connector: fast reads without details, and moves that can fail or hang."""

    def __init__(self, stores: list[StoreHealthInfo], mails: list[MailMessage] | None = None) -> None:
        super().__init__()
        self.stores = list(stores)
        self.mails = mails or []
        self.details: dict[str, MailMessage] = {}
        self.moved: list[str] = []
        self.deleted: list[str] = []
        self.on_move: Any = None

    def get_status(self) -> dict[str, Any]:
        return {"connected": True, "primary_smtp": "me@c.com"}

    def list_stores(self) -> list[StoreHealthInfo]:
        return self.stores

    def list_source_folders(self) -> list[dict[str, str]]:
        return [{"store": "me@c.com", "path": "Inbox", "file_path": ""}]

    def fetch_mails(self, source_store="", source_path="", limit=100, fallback_to_default_inbox=True):
        return [m.model_copy(deep=True) for m in self.mails[:limit]]

    def load_mail_details(self, mails):
        return {m.entry_id: self.details[m.entry_id] for m in mails if m.entry_id in self.details}

    def create_and_mount_store(self, display_name: str, file_path: str) -> StoreHealthInfo:
        info = StoreHealthInfo(name=display_name, file_path=file_path, store_type="pst")
        self.stores.append(info)
        return info

    def move_mail(self, mail, target_store_name, target_folder_path, actions, root_subfolder=""):
        if self.on_move:
            self.on_move(mail)
        self.moved.append(mail.entry_id)
        return f"new_{mail.entry_id}", "sid", target_folder_path

    def delete_copied_mail(self, entry_id: str, store_id: str) -> bool:
        self.deleted.append(entry_id)
        return True


def _real(tmp_path: Path, yaml_text: str = RULE_A, mails=None, stores=(INBOX, PST), active=PST):
    ws = WorkspaceManager(tmp_path / "data", mode="real")
    fake = FakeOutlook(list(stores), mails)
    ws._outlook = fake  # type: ignore[assignment]
    cfg = ws.storage_config
    cfg.store_policy.active_store = StoreRef(name=active.name, path=active.file_path)
    ws.save_storage(cfg)
    ws.save_raw_personal_yaml(yaml_text)
    return ws, fake


def _mail(eid: str, sender: str = "x@c.com", **kw: Any) -> MailMessage:
    return MailMessage(entry_id=eid, sender_email=sender, subject=f"s{eid}", **kw)


# --- 1. Native rules -------------------------------------------------------


@pytest.mark.parametrize(
    "rule",
    [
        "{has_attachment: false}",
        '{any: [{from: "a@b.c"}, {subject: "foo"}]}',
        '{all: [{subject: "foo"}, {subject: "bar"}]}',
        '{from: "a@b.c", subject: "$missing"}',
        '{to: "a@b.c"}',
        "Nguyen Van A",
    ],
)
def test_rules_that_would_change_meaning_stay_on_the_runner(rule: str) -> None:
    plan = compile_native_rules_plan(parse_rules_yaml(f"tree:\n  A:\n    _rule:\n      - {rule}\n"))
    assert plan["compiled_rules"] == []
    assert len(plan["runner_only_rules"]) == 1


def test_native_rules_follow_runner_order_and_keep_flag_actions_local() -> None:
    plan = compile_native_rules_plan(
        parse_rules_yaml(
            """
tree:
  Low:
    _rule: ["a@b.c"]
  High:
    _priority: 1
    _rule: ["a@b.c"]
  Flagged:
    _priority: 2
    _actions: {flag: true}
    _rule: ["f@b.c"]
"""
        )
    )
    assert [c["folder_path"] for c in plan["compiled_rules"]] == ["High", "Low"]
    assert [r["folder_path"] for r in plan["runner_only_rules"]] == ["Flagged"]
    assert "Low" in plan["precedence_warning"] and "High" not in plan["precedence_warning"]


class _FakeRules:
    def __init__(self, fail_on: str = "") -> None:
        self.items = [SimpleNamespace(Name="[MRS:old]"), SimpleNamespace(Name="user rule")]
        self.saved = False
        self.fail_on = fail_on

    @property
    def Count(self) -> int:
        return len(self.items)

    def Item(self, idx: int) -> Any:
        return self.items[idx - 1]

    def Remove(self, name: str) -> None:
        self.items = [r for r in self.items if r.Name != name]

    def Create(self, name: str, _kind: int) -> Any:
        if self.fail_on and self.fail_on in name:
            raise RuntimeError("boom")
        part = lambda: SimpleNamespace(Enabled=False)  # noqa: E731
        rule = SimpleNamespace(
            Name=name,
            ExecutionOrder=1,
            Conditions=SimpleNamespace(
                SenderAddress=part(), Subject=part(), Body=part(), RecipientAddress=part(), HasAttachment=part()
            ),
            Actions=SimpleNamespace(MoveToFolder=part(), MarkAsRead=part(), Stop=part()),
        )
        self.items.insert(0, rule)
        return rule

    def Save(self) -> None:
        self.saved = True


class _FakeFolders(list):
    def Add(self, name: str) -> Any:
        folder = SimpleNamespace(Name=name, Folders=_FakeFolders())
        self.append(folder)
        return folder


@pytest.mark.parametrize("fail_on", ["", "B"])
def test_native_sync_sets_order_and_saves_all_or_nothing(fail_on: str) -> None:
    rules = _FakeRules(fail_on)
    root = SimpleNamespace(Name="Work", Folders=_FakeFolders())
    store = SimpleNamespace(DisplayName="Work", GetRootFolder=lambda: root)
    ns = SimpleNamespace(Stores=[store], DefaultStore=SimpleNamespace(GetRules=lambda: rules))
    conn = OutlookCOMConnector()
    conn._worker.submit = lambda fn, timeout=30.0: fn(None, ns)  # type: ignore[method-assign]
    doc = parse_rules_yaml('tree:\n  A:\n    _rule: ["a@b.c"]\n  B:\n    _rule: ["b@b.c"]\n')

    res = conn.sync_native_rules(doc, "Work")
    if fail_on:
        assert not rules.saved
        assert res["synced_count"] == 0 and res["errors"]
    else:
        assert rules.saved and res["synced_count"] == 2
        order = {r.Name: r.ExecutionOrder for r in rules.items if r.Name.startswith("[MRS:")}
        assert order == {"[MRS:A]": 1, "[MRS:B]": 2}


# --- 2. Conditions that need the full mail ---------------------------------

DETAIL_RULES = """
tree:
  A:
    _rule:
      - {from: "x@c.com", except: [{body: "secret"}]}
  B:
    _rule:
      - {attachment_ext: [".pdf"]}
"""


def test_body_and_attachment_rules_use_full_mail(tmp_path: Path) -> None:
    ws, fake = _real(tmp_path, DETAIL_RULES, [_mail("1", details_loaded=False)])
    long_body = "x" * 1000 + " secret"
    fake.details["1"] = _mail("1", body_text=long_body, attachments=["a.pdf"], has_attachment=True)
    assert [r.matched_folder for r in ws.execute_rules().records] == ["B"]
    row = ws.get_full_state()["mails"][0]
    assert row["match_preview"]["primary_hit"]["folder_path"] == "B"
    assert "body_text" not in row


def test_mail_is_skipped_when_details_cannot_be_read(tmp_path: Path) -> None:
    ws, fake = _real(tmp_path, DETAIL_RULES, [_mail("1", details_loaded=False)])
    summary = ws.execute_rules()
    assert fake.moved == [] and summary.total_errors == 1


# --- 3. Active PST ---------------------------------------------------------


def test_unmounted_active_pst_is_kept_and_blocks_runs(tmp_path: Path) -> None:
    other = StoreHealthInfo(name="Zzz", file_path="D:\\none\\Zzz.pst", store_type="pst")
    ws, fake = _real(tmp_path, mails=[_mail("1")], stores=(INBOX, other))
    state = ws.get_full_state()
    assert ws.active_store_name() == "Work"
    assert any("not open in Outlook" in w for w in state["warnings"])
    with pytest.raises(ValueError):
        ws.execute_rules()
    assert fake.moved == []


def test_unmounted_active_pst_is_reattached_when_file_exists(tmp_path: Path) -> None:
    pst = tmp_path / "Work.pst"
    pst.write_bytes(b"x")
    ws, fake = _real(tmp_path, stores=(INBOX,), active=StoreHealthInfo(name="Work", file_path=str(pst)))
    ws.get_full_state()
    assert [s.name for s in fake.stores] == ["me@c.com", "Work"]
    assert ws.active_store_name() == "Work"


# --- 4 & 10. What a run is allowed to touch --------------------------------


def test_grabbed_and_dropped_mails_are_shown_but_never_executed(tmp_path: Path) -> None:
    ws, fake = _real(tmp_path)
    ws._dropped_mail_cache["G"] = _mail("G", folder_path="Archive")
    ws.ingest_uploaded_mail("a.eml", b"From: x@c.com\nSubject: s\n\nhi")
    assert len(ws.get_full_state()["mails"]) == 2
    summary = ws.execute_rules()
    assert fake.moved == [] and summary.errors == []


def test_run_scans_everything_regardless_of_ui_cache(tmp_path: Path) -> None:
    ws, _ = _real(tmp_path, mails=[_mail(str(i)) for i in range(300)])
    ws.get_full_state()
    assert ws.execute_dry_run()["dry_run"]["matched_count"] == 300
    assert ws.execute_rules().total_moved == 300


# --- 5. Undo log -----------------------------------------------------------


def test_moves_are_logged_even_if_the_run_crashes(tmp_path: Path) -> None:
    ws, fake = _real(tmp_path, mails=[_mail("1"), _mail("2")])

    def crash(mail: MailMessage) -> None:
        if mail.entry_id == "2":
            raise KeyboardInterrupt

    fake.on_move = crash
    with pytest.raises(KeyboardInterrupt):
        ws.execute_rules()
    run = ws.audit.list_runs()[0]
    assert run.total_moved == 1
    assert [r.old_entry_id for r in ws.audit.get_run(run.run_id).records] == ["1"]


def test_move_finishing_after_timeout_is_still_logged(tmp_path: Path) -> None:
    ws, fake = _real(tmp_path, mails=[_mail("1"), _mail("2")])
    pending: Future[Any] = Future()

    def hang(_mail: MailMessage) -> None:
        raise OperationPendingError(pending)

    fake.on_move = hang
    summary = ws.execute_rules()
    assert summary.total_moved == 0 and summary.total_errors == 1  # stopped at the first stuck mail
    pending.set_result(("late", "sid", "A"))
    records = ws.audit.get_run(summary.run_id).records
    assert [r.new_entry_id for r in records] == ["late"]
    assert ws.audit.list_runs()[0].total_moved == 1


def test_worker_cancels_queued_calls_and_reports_running_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    worker = _OutlookSTAWorker()
    monkeypatch.setattr(worker, "start", lambda: None)
    with pytest.raises(TimeoutError) as queued:
        worker.submit(lambda a, n: None, timeout=0.01)
    assert not isinstance(queued.value, OperationPendingError)
    _, fut = worker._queue.get_nowait()
    assert fut is not None and not fut.set_running_or_notify_cancel()

    def start_next() -> None:
        _, running = worker._queue.get()
        assert running is not None
        running.set_running_or_notify_cancel()

    thread = threading.Thread(target=start_next)
    thread.start()
    with pytest.raises(OperationPendingError):
        worker.submit(lambda a, n: None, timeout=0.3)
    thread.join()


def test_failed_post_action_does_not_lose_the_move() -> None:
    class Moved:
        EntryID = "moved"
        UnRead = True

        def Save(self) -> None:
            raise RuntimeError("locked")

    root = SimpleNamespace(Name="Work", Folders=_FakeFolders())
    store = SimpleNamespace(DisplayName="Work", StoreID="sid", GetRootFolder=lambda: root)
    ns = SimpleNamespace(Stores=[store], GetItemFromID=lambda *_: SimpleNamespace(Move=lambda _f: Moved()))
    conn = OutlookCOMConnector()
    conn._worker.submit = lambda fn, timeout=30.0: fn(None, ns)  # type: ignore[method-assign]
    assert conn.move_mail(_mail("1"), "Work", "A", ActionConfig(mark_read=True))[0] == "moved"
    assert "locked" in conn.pop_move_warning()
    assert conn.pop_move_warning() == ""


# --- 6 & 7. Copies and folder paths ----------------------------------------


def test_copy_rule_runs_once_and_undo_deletes_the_copy(tmp_path: Path) -> None:
    yaml_text = 'tree:\n  A:\n    _actions: {copy_instead: true}\n    _rule: ["x@c.com"]\n'
    ws, fake = _real(tmp_path, yaml_text, [_mail("1")])
    first = ws.execute_rules()
    assert first.total_moved == 1
    assert ws.execute_rules().total_moved == 0
    assert ws.undo_run(first.run_id)["restored"] == 1
    assert fake.deleted == ["new_1"]
    assert ws.execute_rules().total_moved == 1


def test_old_audit_db_is_migrated(tmp_path: Path) -> None:
    db = tmp_path / "audit.db"
    AuditLogStore(db)
    with sqlite3.connect(db) as conn:
        conn.execute("ALTER TABLE move_records DROP COLUMN operation")
        for eid, action in (("1", "Copy + Flag"), ("2", "Move")):
            conn.execute(
                "INSERT INTO move_records (run_id, old_entry_id, old_folder_path, new_entry_id, new_folder_path,"
                " matched_folder, action_summary) VALUES ('r', ?, 'Inbox', 'n', 'A', 'A', ?)",
                (eid, action),
            )
    assert AuditLogStore(db).copied_keys() == {("1", "a")}


def test_nested_folder_path_is_kept() -> None:
    assert _folder_path_in_store(SimpleNamespace(FolderPath="\\\\me@c.com\\Projects\\A", Name="A")) == "Projects/A"
    assert _folder_path_in_store(SimpleNamespace(Name="A")) == "A"


# --- 8, 9 & 11. YAML safety ------------------------------------------------

TYPO = 'tree:\n  A:\n    _rule:\n      - {from: "a@b.c", subjct: "only this"}\n      - ok@b.c\n'


def test_typo_is_rejected_on_save_but_only_disables_the_rule_on_load(tmp_path: Path) -> None:
    ws, _ = _real(tmp_path)
    with pytest.raises(ValueError, match="subjct"):
        ws.save_raw_personal_yaml(TYPO)

    ws.personal_rules_path.write_text(TYPO, encoding="utf-8")
    doc, warnings = ws.effective_doc()
    assert [r.enabled for r in doc.tree[0].rules] == [False, True]
    assert any("subjct" in w for w in warnings)
    # An unrelated edit must not destroy what the user typed
    ws.create_folder_node("", "B")
    assert "subjct: only this" in ws.personal_rules_path.read_text(encoding="utf-8")


def test_import_merge_keeps_settings_of_new_folders_only(tmp_path: Path) -> None:
    ws, _ = _real(tmp_path)
    ws.apply_import(
        "tree:\n  A:\n    _priority: 9\n  N:\n    _priority: 5\n    _enabled: false\n"
        '    _actions: {copy_instead: true}\n    _rule: ["n@b.c"]\n',
        provision_folders=False,
    )
    new = find_node(ws.personal_doc.tree, "N")
    assert new is not None and (new.priority, new.enabled, new.actions.copy_instead) == (5, False, True)
    assert find_node(ws.personal_doc.tree, "A").priority is None


def test_team_branch_settings_apply_even_with_personal_subfolder(tmp_path: Path) -> None:
    team = tmp_path / "team.yaml"
    team.write_text('tree:\n  T:\n    _rule: ["t@b.c"]\n', encoding="utf-8")
    ws, _ = _real(tmp_path)
    ws.update_team_sources([TeamSource(name="t", path=str(team))])
    ws.create_folder_node("T", "sub")

    def effective() -> Any:
        return find_node(ws.effective_doc()[0].tree, "T")

    ws.update_folder_node("T", enabled=False, actions=ActionConfig(flag=True))
    assert (effective().enabled, effective().actions.flag) == (False, True)
    ws.update_folder_node("T", enabled=True, actions=ActionConfig())
    assert (effective().enabled, effective().actions.flag) == (True, False)


def test_remap_folder_survives_reload(tmp_path: Path) -> None:
    ws, _ = _real(tmp_path)
    ws.update_folder_node("A", remap_folder="Z/Q")
    assert ws.personal_doc.tree[0].remapped_folder == "Z/Q"


def test_parallel_edits_are_not_lost(tmp_path: Path) -> None:
    ws, _ = _real(tmp_path)
    threads = [threading.Thread(target=ws.create_folder_node, args=("", f"F{i}")) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(ws.personal_doc.tree) == 13
    assert not list(ws.data_dir.glob("*.tmp"))
