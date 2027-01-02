"""Regression tests for mail-routing, undo and config-safety bugs (fake Outlook only, no COM)."""

from __future__ import annotations

import sqlite3
import threading
import time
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
from mail_rule_studio.core.workspace import MoveJob, WorkspaceManager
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


def _move(ws: WorkspaceManager, fake: FakeOutlook, actions: ActionConfig | None = None):
    """Move every fake mail to "A" through the code that year split uses."""
    jobs = [
        MoveJob(m, "A", actions or ActionConfig(), matched_folder="A", rule_label="r", summary="Move")
        for m in fake.mails
    ]
    with ws._exclusive_run():
        return ws._run_moves(jobs, run_prefix="t", source_folder="Inbox", total_scanned=len(jobs))


# --- 1. Native rules -------------------------------------------------------


@pytest.mark.parametrize(
    "rule",
    [
        "{has_attachment: false}",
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


def test_native_rules_follow_runner_order_and_keep_mark_read_local() -> None:
    plan = compile_native_rules_plan(
        parse_rules_yaml(
            """
tree:
  Low:
    _rule: ["a@b.c"]
  High:
    _priority: 1
    _rule: ["a@b.c"]
  MarkedRead:
    _priority: 2
    _actions: {mark_read: true}
    _rule: ["f@b.c"]
"""
        )
    )
    assert [c["folder_path"] for c in plan["compiled_rules"]] == ["High", "Low"]
    assert [r["folder_path"] for r in plan["runner_only_rules"]] == ["MarkedRead"]
    assert "Low" in plan["precedence_warning"] and "High" not in plan["precedence_warning"]


class _FakeFolders(list):
    def Add(self, name: str) -> Any:
        folder = SimpleNamespace(Name=name, Folders=_FakeFolders())
        self.append(folder)
        return folder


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
    row = ws.get_full_state()["mails"][0]
    assert row["match_preview"]["primary_hit"]["folder_path"] == "B"
    assert "body_text" not in row


# --- 3. Active PST ---------------------------------------------------------


def test_unmounted_active_pst_is_kept_and_not_replaced(tmp_path: Path) -> None:
    other = StoreHealthInfo(name="Zzz", file_path="D:\\none\\Zzz.pst", store_type="pst")
    ws, fake = _real(tmp_path, mails=[_mail("1")], stores=(INBOX, other))
    state = ws.get_full_state()
    assert ws.active_store_name() == "Work"
    assert any("not open in Outlook" in w for w in state["warnings"])
    with pytest.raises(ValueError):
        ws.provision_active_store_folders()
    assert [s.name for s in fake.stores] == ["me@c.com", "Zzz"]


def test_unmounted_active_pst_is_reattached_when_file_exists(tmp_path: Path) -> None:
    pst = tmp_path / "Work.pst"
    pst.write_bytes(b"x")
    ws, fake = _real(tmp_path, stores=(INBOX,), active=StoreHealthInfo(name="Work", file_path=str(pst)))
    ws.get_full_state()
    assert [s.name for s in fake.stores] == ["me@c.com", "Work"]
    assert ws.active_store_name() == "Work"


# --- 4. Preview never moves mail -------------------------------------------


def test_previewing_matches_moves_nothing(tmp_path: Path) -> None:
    ws, fake = _real(tmp_path, mails=[_mail("1")])
    ws._dropped_mail_cache["G"] = _mail("G", folder_path="Archive")
    ws.ingest_uploaded_mail("a.eml", b"From: x@c.com\nSubject: s\n\nhi")
    state = ws.get_full_state()
    assert len(state["mails"]) == 3 and state["dry_run"]["matched_count"] >= 1
    assert fake.moved == [] and ws.audit.list_runs() == []


# --- 5. Undo log -----------------------------------------------------------


def test_moves_are_logged_even_if_the_run_crashes(tmp_path: Path) -> None:
    ws, fake = _real(tmp_path, mails=[_mail("1"), _mail("2")])

    def crash(mail: MailMessage) -> None:
        if mail.entry_id == "2":
            raise KeyboardInterrupt

    fake.on_move = crash
    with pytest.raises(KeyboardInterrupt):
        _move(ws, fake)
    run = ws.audit.list_runs()[0]
    assert run.total_moved == 1
    assert [r.old_entry_id for r in ws.audit.get_run(run.run_id).records] == ["1"]


def test_move_finishing_after_timeout_is_still_logged(tmp_path: Path) -> None:
    ws, fake = _real(tmp_path, mails=[_mail("1"), _mail("2")])
    pending: Future[Any] = Future()

    def hang(_mail: MailMessage) -> None:
        raise OperationPendingError(pending)

    fake.on_move = hang
    summary = _move(ws, fake)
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


def _stuck_outlook(monkeypatch: pytest.MonkeyPatch, busy: float) -> OutlookCOMConnector:
    """Outlook works on a call that does not return, for `busy` seconds already."""
    conn = OutlookCOMConnector()
    monkeypatch.setattr(conn._worker, "start", lambda: None)
    conn._worker._call_started = time.monotonic() - busy
    return conn


def test_stuck_outlook_is_reported_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mail_rule_studio.connectors.outlook_com.sys.platform", "win32")
    conn = _stuck_outlook(monkeypatch, 40)
    started = time.monotonic()
    status = conn.get_status()
    with pytest.raises(TimeoutError):
        conn.read_managed_rules()
    assert time.monotonic() - started < 3
    assert status["busy"] and not status["connected"] and "password" in status["error"]


def test_tree_is_shown_and_edited_while_outlook_does_not_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = WorkspaceManager(tmp_path / "data", mode="real")
    release, asked = threading.Event(), []

    class Stuck(OutlookCOMConnector):
        def get_status(self) -> dict[str, Any]:
            return {"connector": "outlook_com", "connected": True}

        def list_stores(self) -> Any:
            asked.append("stores")
            release.wait(10)
            raise TimeoutError("Outlook is busy")

        def list_source_folders(self) -> Any:
            asked.append("sources")
            return []

    ws._outlook = Stuck()
    result: list[dict[str, Any]] = []
    loading = threading.Thread(target=lambda: result.append(ws.get_full_state()))
    loading.start()
    while not asked:
        time.sleep(0.005)
    started = time.monotonic()
    assert ws.get_local_state()["status"]["connecting"]
    ws.create_folder_node("", "Team")
    state = ws.get_edit_state()
    assert time.monotonic() - started < 2
    assert [n["name"] for n in state["effective_doc"]["tree"]] == ["Team"] and state["status"]["connecting"]
    release.set()
    loading.join()
    # It says so, and does not ask for more behind the call that is stuck
    assert not result[0]["status"]["connected"] and result[0]["status"]["error"] == "Outlook is busy"
    assert asked == ["stores"]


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


def test_undo_of_a_copy_deletes_the_copy(tmp_path: Path) -> None:
    ws, fake = _real(tmp_path, mails=[_mail("1")])
    run = _move(ws, fake, ActionConfig(copy_instead=True))
    assert run.total_moved == 1
    assert ws.undo_run(run.run_id)["restored"] == 1
    assert fake.deleted == ["new_1"]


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
    AuditLogStore(db)
    with sqlite3.connect(db) as conn:
        rows = conn.execute("SELECT old_entry_id, operation FROM move_records ORDER BY old_entry_id").fetchall()
    assert rows == [("1", "copy"), ("2", "move")]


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


# --- Tree edits must not wait for Outlook ----------------------------------

TREE = 'tree:\n  B:\n    _rule: ["x@c.com"]\n  A: {}\n'


def _count_outlook_reads(fake: FakeOutlook, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    for name in ("get_status", "list_stores", "list_source_folders", "fetch_mails", "load_mail_details"):
        real = getattr(fake, name)
        monkeypatch.setattr(fake, name, lambda *a, _n=name, _r=real, **k: (calls.append(_n), _r(*a, **k))[1])
    return calls


def test_tree_edit_reuses_the_last_outlook_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, fake = _real(tmp_path, TREE, [_mail("1", details_loaded=False)])
    full = ws.get_full_state()
    calls = _count_outlook_reads(fake, monkeypatch)

    ws.move_folder_node("B", "A")
    state = ws.get_edit_state()

    assert calls == []
    assert state["dry_run"]["folder_counts"] == {"A/B": 1}
    for key in ("status", "stores_info", "source_folders", "warnings"):
        assert state[key] == full[key]

    # A rule that needs the full mail still gets it
    fake.details["1"] = _mail("1", body_text="hello", details_loaded=True)
    ws.add_rules_to_folder("A", [{"body": "hello"}])
    ws.get_edit_state()
    assert calls == ["load_mail_details"]


def test_edit_state_reads_outlook_again_when_the_last_read_is_outdated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, fake = _real(tmp_path, TREE, [_mail("1")])
    ws.get_full_state()
    calls = _count_outlook_reads(fake, monkeypatch)

    fake.mails = []
    ws.invalidate_inbox_cache()  # what every mail move does
    assert ws.get_edit_state()["mails"] == []
    assert "fetch_mails" in calls

    calls.clear()
    cfg = ws.storage_config
    cfg.store_policy.active_store = StoreRef(name="Other", path="D:\\none\\Other.pst")
    ws.save_storage(cfg)
    ws.get_edit_state()
    assert "list_stores" in calls


def test_moving_a_folder_to_a_missing_parent_is_a_clear_error(tmp_path: Path) -> None:
    ws, _ = _real(tmp_path, TREE)
    with pytest.raises(ValueError, match="Target folder not found"):
        ws.move_folder_node("B", "Nowhere")
    assert find_node(ws.personal_doc.tree, "B") is not None


def test_dropped_exchange_mail_suggests_the_real_sender_address(tmp_path: Path) -> None:
    dn = "/o=exchangelabs/ou=x/cn=recipients/cn=an"
    ws, fake = _real(tmp_path, TREE, [_mail("1", dn, details_loaded=False)])
    fake.details["1"] = _mail("1", "an@c.com")
    option = ws.infer_for_drop(["1"], "A")[0]
    assert option.key == "exact_sender" and option.recommended
    assert option.rules[0].all[0].value == "an@c.com"


def test_dropping_mails_without_any_sender_suggests_no_empty_rule(tmp_path: Path) -> None:
    ws, _ = _real(tmp_path, TREE, [_mail("1", ""), _mail("2", "")])
    assert all(o.rules for o in ws.infer_for_drop(["1", "2"], "A"))
