"""Split mail by sent year, and "no PST is created unless asked" (fake connector and fake COM objects only)."""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mail_rule_studio.api.app import create_app
from mail_rule_studio.connectors import outlook_year_split
from mail_rule_studio.connectors.base import OperationPendingError
from mail_rule_studio.connectors.outlook_com import OutlookCOMConnector
from mail_rule_studio.connectors.outlook_year_split import (
    PR_MESSAGE_FLAGS,
    PR_MESSAGE_SIZE,
    PR_SENDER_SMTP_ADDRESS,
)
from mail_rule_studio.connectors.sandbox import SandboxConnector
from mail_rule_studio.core import source_reader, year_split
from mail_rule_studio.core.source_reader import FolderReader
from mail_rule_studio.core.models import (
    ActionConfig,
    ExecutionMoveRecord,
    ExecutionRunSummary,
    MailMessage,
    SourceFolderConfig,
    StoreHealthInfo,
    StorePolicy,
    StoreRef,
)
from mail_rule_studio.core.workspace import MissingStoreFileError, RunBusyError, WorkspaceManager
from mail_rule_studio.core.year_split import pick_store_for_year

GB = 1024**3
THIS_YEAR = datetime.now().year


# --- Fake connector ---------------------------------------------------------


class FakeStores(SandboxConnector):
    """In-memory Outlook: a mailbox, plus PST stores that exist on disk (so create/attach can be told apart)."""

    def __init__(self) -> None:
        super().__init__()
        self._mails, self._stores, self._store_folders = {}, {}, {}
        self.created: list[str] = []
        self.batches: list[int] = []
        self.on_move: Any = None
        self.on_batch: Any = None
        self.add_store("me@c.com", "imap", is_default=True)

    def get_status(self) -> dict[str, Any]:
        return {"connected": True, "primary_smtp": "me@c.com"}

    def list_source_folders(self) -> list[dict[str, str]]:
        return [{"store": "me@c.com", "path": "Inbox", "file_path": ""}]

    def add_store(self, name: str, store_type: str = "pst", size: int = 0, path: str = "", **kw: Any) -> None:
        self._stores[name] = StoreHealthInfo(
            name=name,
            store_id=f"id:{name}",
            file_path=path or f"D:\\none\\{name}.pst",
            store_type=store_type,
            size_bytes=size,
            **kw,
        )
        self._store_folders.setdefault(name, set())

    def add_mail(self, eid: str, sent: str, received: str = "", folder: str = "Inbox", store: str = "me@c.com") -> None:
        self._mails[eid] = MailMessage(
            entry_id=eid,
            store_id=f"id:{store}",
            store_name=store,
            folder_path=folder,
            subject=eid,
            sent_at=sent,
            received_at=received,
        )
        self._store_folders[store].add(folder)

    def create_and_mount_store(self, display_name: str, file_path: str) -> StoreHealthInfo:
        self.created.append(file_path)
        Path(file_path).write_bytes(b"new")
        return super().create_and_mount_store(display_name, file_path).model_copy(update={"is_active": True})

    def attach_existing_store(self, file_path: str, fallback_name: str = "") -> StoreHealthInfo:
        assert Path(file_path).is_file()
        self.add_store("Name in the file", path=file_path)
        return self._stores["Name in the file"]

    def iter_folder_headers(self, store_name: str, folder_path: str, start: int, count: int) -> Any:
        self.batches.append(start)
        if self.on_batch:
            self.on_batch(folder_path)
        return super().iter_folder_headers(store_name, folder_path, start, count)

    def move_mail(self, mail: Any, *args: Any, **kwargs: Any) -> Any:
        if self.on_move:
            self.on_move(mail)
        return super().move_mail(mail, *args, **kwargs)

    def where(self) -> dict[str, tuple[str, str]]:
        return {m.subject: (m.store_name, m.folder_path) for m in self._mails.values()}


def _ws(tmp_path: Path) -> tuple[WorkspaceManager, FakeStores]:
    ws = WorkspaceManager(tmp_path / "data", mode="real")
    fake = FakeStores()
    fake.add_store("Work")
    ws._outlook = fake  # type: ignore[assignment]
    cfg = ws.storage_config
    cfg.store_policy.base_dir = str(tmp_path)
    cfg.store_policy.active_store = StoreRef(name="Work", path="D:\\none\\Work.pst", root_subfolder="Root")
    ws.save_storage(cfg)
    return ws, fake


def _wait(ws: WorkspaceManager, job_id: str) -> dict[str, Any]:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        job = ws.year_split.get_job(job_id).public()
        if job["status"] != "running":
            return job
        time.sleep(0.005)
    raise AssertionError("job did not finish")


def _scan(ws: WorkspaceManager, folder: str = "", store: str = "me@c.com", sub: bool = True) -> dict[str, Any]:
    job = _wait(ws, ws.year_split.start_scan(store, folder, sub))
    assert job["status"] == "done", job
    return job


def _move(ws: WorkspaceManager, scan: dict[str, Any], targets: dict[str, str]) -> dict[str, Any]:
    return _wait(ws, ws.year_split.start_move(scan["job_id"], targets))


def _counts(scan: dict[str, Any]) -> dict[int, int]:
    return {y["year"]: y["count"] for y in scan["result"]["years"]}


# --- Scan -------------------------------------------------------------------


def test_year_is_the_sent_year_with_received_as_fallback(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_mail("boundary", "2025-12-31T23:58:00", "2026-01-01T00:03:00")
    fake.add_mail("no sent date", "", "2026-02-01T10:00:00")
    fake.add_mail("undated", "", "")
    fake.add_mail("now", f"{THIS_YEAR}-01-01T00:00:00")
    scan = _scan(ws)
    assert _counts(scan) == {2025: 1, 2026: 1} | {THIS_YEAR: _counts(scan)[THIS_YEAR]}
    assert scan["result"]["undated"] == 1 and scan["result"]["total"] == 4
    assert [y["year"] for y in scan["result"]["years"] if y["is_current_year"]] == [THIS_YEAR]


def test_scan_reads_every_batch_and_respects_the_folder_choice(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    for i in range(1203):
        fake.add_mail(f"m{i}", "2024-05-01T00:00:00", folder="A")
    fake.add_mail("sub", "2024-05-01T00:00:00", folder="A/B")
    fake.add_mail("other", "2024-05-01T00:00:00", folder="AB")
    assert _counts(_scan(ws, "A", sub=False)) == {2024: 1203}
    assert fake.batches == [0, 500, 1000]
    assert _counts(_scan(ws, "a", sub=True)) == {2024: 1204}
    assert _counts(_scan(ws, "")) == {2024: 1205}


def test_one_unreadable_folder_is_reported_but_a_stuck_outlook_stops_the_scan(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_mail("a", "2024-01-01", folder="A")
    fake.add_mail("b", "2024-01-01", folder="B")

    def fail(exc: Exception) -> Any:
        def _raise(folder: str) -> None:
            if folder == "A":
                raise exc

        return _raise

    fake.on_batch = fail(RuntimeError("denied"))
    result = _scan(ws)["result"]
    assert result["total"] == 1 and "denied" in result["warnings"][0]
    for folder, exc in (("A", RuntimeError("denied")), ("", TimeoutError("busy"))):
        fake.on_batch = fail(exc)
        job = _wait(ws, ws.year_split.start_scan("me@c.com", folder))
        assert job["status"] == "error" and job["error"] == str(exc)
    fake.on_batch = None
    assert _scan(ws)["result"]["total"] == 2  # the run lock was released


def test_suggested_stores() -> None:
    def pst(name: str, status: str = "ok", kind: str = "pst") -> StoreHealthInfo:
        return StoreHealthInfo(name=name, status=status, store_type=kind)  # type: ignore[arg-type]

    policy = StorePolicy()
    stores = [pst("Mail_2025_02"), pst("Mail_2025_10"), pst("Mail_2025_11", "over_limit"), pst("Zed 2025")]
    assert pick_store_for_year(stores, 2025, policy).name == "Mail_2025_10"
    assert pick_store_for_year([pst("Zed 2025"), pst("x12025"), pst("2025", kind="imap")], 2025, policy).name == "Zed 2025"
    assert pick_store_for_year([pst("Mail_2025_01", "error")], 2025, policy) is None


def test_scan_suggests_existing_or_new_store_without_creating_it(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_store("Mail_2025_01", size=3 * GB)
    fake.add_store("Mail_2024_01", size=99 * GB)
    fake.add_mail("a", "2025-01-01")
    fake.add_mail("b", "2024-01-01")
    years = {y["year"]: y for y in _scan(ws)["result"]["years"]}
    assert years[2025]["suggested_store"] == "Mail_2025_01"
    assert years[2024]["suggested_store"] is None  # over the size limit
    assert years[2024]["suggested_new"] == {"name": "Mail_2024_02", "path": str(tmp_path / "Mail_2024_02.pst"), "exists": False}
    assert fake.created == [] and not list(tmp_path.glob("*.pst"))


# --- Move, cancel, undo -----------------------------------------------------


def test_move_keeps_paths_ignores_active_root_and_undo_restores_exactly(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_store("P25")
    fake.add_mail("nested", "2025-12-31T23:59:00", "2026-01-01T00:01:00", folder="Projects/A/Deep")
    fake.add_mail("inbox", "2025-01-01")
    fake.add_mail("other year", "2026-01-01")
    fake.add_mail("undated", "")
    before = fake.where()
    scan = _scan(ws)
    job = _move(ws, scan, {"2025": "P25"})
    result = job["result"]
    assert job["status"] == "done" and (job["processed"], job["total"]) == (2, 2)
    assert (result["moved"], result["skipped"], result["errors"], result["remaining"]) == (2, 0, [], 0)
    assert fake.where() == before | {"nested": ("P25", "Projects/A/Deep"), "inbox": ("P25", "Inbox")}
    assert ws.active_store_name() == "Work"
    assert ws.audit.list_runs()[0].active_store == "P25"
    with pytest.raises(ValueError, match="Nothing is left"):
        ws.year_split.start_move(scan["job_id"], {"2025": "P25"})
    assert ws.undo_run(result["run_id"])["restored"] == 2
    assert fake.where() == before


def test_cancel_then_resume_moves_only_the_rest(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_store("P25")
    for i in range(6):
        fake.add_mail(f"m{i}", "2025-01-01")
    scan = _scan(ws)
    asked: list[str] = []
    ready = threading.Event()
    job_id = ""

    def cancel_on_second(mail: MailMessage) -> None:
        ready.wait(5)
        asked.append(mail.subject)
        if len(asked) == 2:
            ws.year_split.cancel_job(job_id)

    fake.on_move = cancel_on_second
    job_id = ws.year_split.start_move(scan["job_id"], {"2025": "P25"})
    with pytest.raises(RunBusyError):
        ws.year_split.start_scan("me@c.com")
    with pytest.raises(RunBusyError):
        ws.undo_run("any")
    ready.set()
    job = _wait(ws, job_id)
    assert job["status"] == "cancelled"
    assert (job["result"]["moved"], job["result"]["remaining"], job["result"]["errors"]) == (2, 4, [])
    assert ws.audit.list_runs()[0].status == "stopped"

    fake.on_move = lambda mail: asked.append(mail.subject)
    assert _move(ws, scan, {"2025": "P25"})["result"]["moved"] == 4
    assert sorted(asked) == [f"m{i}" for i in range(6)]
    # The cancelled part has its own undo entry
    assert ws.undo_run(job["result"]["run_id"])["restored"] == 2
    assert sum(1 for store, _ in fake.where().values() if store == "me@c.com") == 2


def test_cancelled_scan_has_no_result_and_cannot_be_moved(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_mail("a", "2025-01-01")
    ready = threading.Event()
    fake.on_batch = lambda _folder: ready.wait(5)
    job_id = ws.year_split.start_scan("me@c.com")
    with pytest.raises(ValueError, match="not finished"):
        ws.year_split.start_move(job_id, {"2025": "Work"})
    ws.year_split.cancel_job(job_id)
    ready.set()
    job = _wait(ws, job_id)
    assert job["status"] == "cancelled" and job["result"] is None
    with pytest.raises(ValueError):
        ws.year_split.start_move(job_id, {"2025": "Work"})


def test_mail_already_in_the_target_store_is_skipped(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_store("P24")
    fake.add_mail("stay", "2025-01-01", store="Work", folder="A")
    fake.add_mail("go", "2024-01-01", store="Work", folder="A")
    result = _move(ws, _scan(ws, store="Work"), {"2025": "Work", "2024": "P24"})["result"]
    assert (result["moved"], result["skipped"], result["remaining"]) == (1, 1, 0)
    assert fake.where() == {"stay": ("Work", "A"), "go": ("P24", "A")}
    only_same = _move(ws, _scan(ws, store="Work"), {"2025": "Work"})["result"]
    assert only_same == {"run_id": "", "moved": 0, "skipped": 1, "errors": [], "remaining": 0}


def test_targets_are_checked_before_anything_moves(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_store("P25")
    fake.add_mail("a", "2025-01-01")
    scan = _scan(ws)
    del fake._stores["P25"]
    for targets in ({"2025": "P25"}, {"1999": "Work"}, {"undated": "Work"}, {}, {"2025": " "}):
        with pytest.raises(ValueError):
            ws.year_split.start_move(scan["job_id"], targets)
    fake._stores["copy"] = fake._stores["Work"]
    with pytest.raises(ValueError, match="2 open stores"):
        ws.year_split.start_move(scan["job_id"], {"2025": "Work"})
    assert fake.where() == {"a": ("me@c.com", "Inbox")}


def test_undo_fails_for_the_mail_when_its_original_store_is_closed(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_store("Old")
    fake.add_store("P25")
    fake.add_mail("a", "2025-01-01", store="Old", folder="X/Y")
    run_id = _move(ws, _scan(ws, store="Old"), {"2025": "P25"})["result"]["run_id"]
    closed = fake._stores.pop("Old")
    res = ws.undo_run(run_id)
    assert res["restored"] == 0 and len(res["failed"]) == 1
    assert fake.where() == {"a": ("P25", "X/Y")}
    fake._stores["Old"] = closed
    assert ws.undo_run(run_id)["restored"] == 1
    assert fake.where() == {"a": ("Old", "X/Y")}


def test_undo_finishing_after_a_timeout_is_still_logged(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_store("P25")
    fake.add_mail("a", "2025-01-01")
    fake.add_mail("b", "2025-01-01")
    run_id = _move(ws, _scan(ws), {"2025": "P25"})["result"]["run_id"]
    pending: Future[Any] = Future()
    calls: list[str] = []

    def hang(**kwargs: Any) -> None:
        calls.append(kwargs["new_entry_id"])
        raise OperationPendingError(pending)

    fake.restore_moved_mail = hang  # type: ignore[method-assign]
    res = ws.undo_run(run_id)
    assert (res["restored"], len(res["failed"]), len(calls)) == (0, 1, 1)
    pending.set_result(None)
    assert [r.undone for r in ws.audit.get_run(run_id).records] == [True, False]


def test_move_stops_when_every_mail_fails(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_store("P25")
    for i in range(60):
        fake.add_mail(f"m{i}", "2025-01-01")

    def fail(_mail: MailMessage) -> None:
        raise RuntimeError("disk full")

    fake.on_move = fail
    result = _move(ws, _scan(ws), {"2025": "P25"})["result"]
    assert (result["moved"], result["remaining"]) == (0, 60)
    assert len(result["errors"]) == year_split.MAX_CONSECUTIVE_FAILURES + 1


def test_closing_the_app_stops_the_job_after_the_current_mail(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_store("P25")
    for i in range(200):
        fake.add_mail(f"m{i}", "2025-01-01")
    first = threading.Event()

    def slow(_mail: MailMessage) -> None:
        first.set()
        time.sleep(0.02)

    fake.on_move = slow
    job_id = ws.year_split.start_move(_scan(ws)["job_id"], {"2025": "P25"})
    assert first.wait(5)
    ws.close()
    job = ws.year_split.get_job(job_id)
    assert job.status == "cancelled" and job.result is not None
    moved = sum(1 for store, _ in fake.where().values() if store == "P25")
    assert 0 < moved == ws.audit.list_runs()[0].total_moved < 200


# --- Creating PST files -----------------------------------------------------


def test_create_store_keeps_the_active_store(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    before = ws.storage_config.store_policy.active_store
    created = ws.year_split.create_store(2024)
    assert created["name"] == "Mail_2024_01" and created["is_active"] is False
    assert fake.created == [str(tmp_path / "Mail_2024_01.pst")]
    ws.get_full_state()
    assert ws.storage_config.store_policy.active_store == before


def test_create_store_is_not_picked_as_active_when_none_was_chosen(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    cfg = ws.storage_config
    cfg.store_policy.active_store = None
    ws.save_storage(cfg)
    ws.year_split.create_store(2024, name="Zzz")
    ws.get_full_state()
    assert ws.active_store_name() == "Work"


def test_create_store_refuses_existing_files_and_bad_names(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    existing = tmp_path / "Old.pst"
    existing.write_bytes(b"data")
    bad: list[dict[str, Any]] = [
        {"path": str(existing)},
        {"name": "Old"},
        {"name": "Work"},
        {"name": "a/b"},
        {"name": ".."},
        {"name": "CON"},
        {"name": "ok", "path": str(tmp_path / ".." / "x.pst")},
        {"name": "ok", "path": str(tmp_path / "a?.pst")},
        {"name": "ok", "path": "C:rel.pst"},
    ]
    for kwargs in bad:
        with pytest.raises(ValueError):
            ws.year_split.create_store(2024, **kwargs)
    with pytest.raises(ValueError):
        ws.year_split.create_store(24)
    assert fake.created == [] and existing.read_bytes() == b"data"
    # Dots in a name are not a file extension
    assert ws.year_split.create_store(2024, name="Mail v1.2")["file_path"] == str(tmp_path / "Mail v1.2.pst")


def test_missing_active_pst_is_never_created_automatically(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    missing = tmp_path / "Gone.pst"
    cfg = ws.storage_config
    cfg.store_policy.active_store = StoreRef(name="Gone", path=str(missing))
    ws.save_storage(cfg)
    ws.create_folder_node("", "A")

    state = ws.get_full_state()
    assert any("not open in Outlook" in w for w in state["warnings"])
    for call in (ws.ensure_active_store_attached, ws.provision_active_store_folders):
        with pytest.raises(MissingStoreFileError, match="Gone"):
            call()
    imported = ws.apply_import('tree:\n  N:\n    _rule: ["n@b.c"]\n')
    assert "Gone" in imported["provision_error"]
    assert fake.created == [] and not missing.exists()

    # Explicit user action
    ws.attach_pst_store(str(missing), "Gone")
    assert fake.created == [str(missing)]


def _without_target(tmp_path: Path, active: StoreRef | None) -> tuple[WorkspaceManager, FakeStores]:
    ws, fake = _ws(tmp_path)
    fake._stores.pop("Work")
    ws.save_raw_personal_yaml('tree:\n  A:\n    _rule: ["a@b.c"]\n')
    cfg = ws.storage_config
    cfg.store_policy.active_store = active
    ws.save_storage(cfg)
    return ws, fake


@pytest.mark.parametrize("active", [None, StoreRef(name="me@c.com", path="D:\\none\\me@c.com.ost")])
def test_pst_is_created_once_when_there_is_no_target(tmp_path: Path, active: StoreRef | None) -> None:
    ws, fake = _without_target(tmp_path, active)
    path = str(tmp_path / f"Mail_{date.today().year}_01.pst")
    state = ws.get_full_state()
    assert any("Created" in w and path in w for w in state["warnings"])
    assert fake.created == [path] and ws.storage_config.store_policy.active_store.path == path
    assert not any("Created" in w for w in ws.get_full_state()["warnings"])
    assert fake.created == [path]


def test_existing_pst_of_this_year_is_opened_instead_of_creating_another(tmp_path: Path) -> None:
    ws, fake = _without_target(tmp_path, None)
    pst = tmp_path / f"Mail_{date.today().year}_02.pst"
    pst.write_bytes(b"x")
    assert any("Opened" in w for w in ws.get_full_state()["warnings"])
    assert fake.created == [] and ws.storage_config.store_policy.active_store.path == str(pst)


def test_automatic_pst_can_be_turned_off_and_a_failure_is_not_repeated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, fake = _without_target(tmp_path, None)
    cfg = ws.storage_config
    cfg.store_policy.auto_create_pst = False
    ws.save_storage(cfg)
    assert any("No PST file is selected" in w for w in ws.get_full_state()["warnings"])
    assert fake.created == []

    calls: list[str] = []

    def blocked(name: str, path: str) -> StoreHealthInfo:
        calls.append(path)
        raise RuntimeError("blocked by policy")

    monkeypatch.setattr(fake, "create_and_mount_store", blocked)
    cfg.store_policy.auto_create_pst = True
    ws.save_storage(cfg)
    for _ in range(2):
        assert any("blocked by policy" in w for w in ws.get_full_state()["warnings"])
    assert len(calls) == 1


def test_target_with_outlooks_default_name_is_named_after_its_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = str(tmp_path / "Mail_2027_01.pst")
    ws, fake = _without_target(tmp_path, StoreRef(name="Outlook Data File", path=path))
    fake.add_store("Outlook Data File", path=path)

    def rename(file_path: str, name: str) -> str:
        store = fake._stores.pop("Outlook Data File")
        fake._stores[name] = store.model_copy(update={"name": name})
        return name

    monkeypatch.setattr(fake, "rename_store", rename, raising=False)
    ws.get_full_state()
    active = ws.storage_config.store_policy.active_store
    assert (active.name, active.path) == ("Mail_2027_01", path)
    ws.get_full_state()
    assert ws.storage_config.store_policy.active_store.name == "Mail_2027_01"


def test_real_connector_names_a_pst_through_property_accessor() -> None:
    class Opened:
        StoreID, FilePath = "id", "D:\\pst\\New.pst"

        def __init__(self, name: str) -> None:
            self._name = name
            self.PropertyAccessor = SimpleNamespace(SetProperty=self._set)

        DisplayName = property(lambda self: self._name)  # read-only, as in Outlook

        def _set(self, tag: str, value: str) -> None:
            assert tag.endswith("0x3001001F")
            self._name = value

    ns = SimpleNamespace(Stores=[Opened("Outlook Data File"), Opened("Outlook Data File")])
    conn = OutlookCOMConnector()
    conn._worker.submit = lambda fn, timeout=30.0: fn(None, ns)  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="2 Outlook data files"):
        conn._find_store(ns, "Outlook Data File")
    assert conn.rename_store("D:\\pst\\New.pst", "New") == "New"
    assert conn._find_store(ns, "new") is ns.Stores[0]


def test_existing_pst_keeps_its_own_name_when_reattached(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    pst = tmp_path / "Moved.pst"
    pst.write_bytes(b"x")
    cfg = ws.storage_config
    cfg.store_policy.active_store = StoreRef(name="Old label", path=str(pst))
    ws.save_storage(cfg)
    assert ws.ensure_active_store_attached()["name"] == "Name in the file"
    assert ws.active_store_name() == "Name in the file"
    assert fake.created == []


# --- API --------------------------------------------------------------------


def test_api_flow_in_sandbox(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path / "data", web_dir=tmp_path / "no_web", auth_token="t", mode="demo")
    ws = app.state.workspace
    cfg = ws.storage_config
    cfg.store_policy.base_dir = str(tmp_path)
    ws.save_storage(cfg)
    client = TestClient(app)
    assert client.get("/api/year-split/folders", params={"store": "Mail_2027_01"}).status_code == 401
    client.headers["X-MRS-Token"] = "t"

    def finish(response: Any) -> dict[str, Any]:
        assert response.status_code == 200, response.text
        _wait(ws, response.json()["job_id"])
        return client.get(f"/api/year-split/jobs/{response.json()['job_id']}").json()

    folders = client.get("/api/year-split/folders", params={"store": "Mail_2027_01"}).json()["folders"]
    assert "02_Vendors/Automation" in folders
    scan = finish(
        client.post("/api/year-split/scan", json={"store": "Mail_2027_01", "folder_path": "02_Vendors"})
    )
    assert set(scan) == {"job_id", "kind", "status", "processed", "total", "error", "result"}
    assert (scan["kind"], scan["status"]) == ("scan", "done")
    assert _counts(scan) == {2025: 3, 2026: 1} and scan["result"]["undated"] == 1
    assert scan["result"]["years"][0]["suggested_store"] == "Mail_2025_01"

    made = client.post("/api/year-split/create-store", json={"year": 2026, "name": "Vendors 2026"})
    assert made.status_code == 200 and made.json()["store"]["name"] == "Vendors 2026"
    assert client.get("/api/state").json()["storage_config"]["store_policy"]["active_store"]["name"] != "Vendors 2026"
    again = client.post("/api/year-split/create-store", json={"year": 2026, "name": "Vendors 2026"})
    assert again.status_code == 400 and "already" in again.json()["detail"]

    body = {"scan_job_id": scan["job_id"], "targets": {"2025": "Mail_2025_01", "2026": "Vendors 2026"}}
    move = finish(client.post("/api/year-split/move", json=body))
    assert move["kind"] == "move" and move["result"]["moved"] == 4
    undo = client.post(f"/api/execute/undo/{move['result']['run_id']}")
    assert undo.status_code == 200 and undo.json()["restored"] == 4

    assert client.get("/api/year-split/jobs/nope").status_code == 404
    assert client.post("/api/year-split/jobs/nope/cancel").status_code == 404
    assert client.post(f"/api/year-split/jobs/{scan['job_id']}/cancel").json() == {"ok": True}
    assert client.post("/api/year-split/scan", json={"store": "nope"}).status_code == 400
    with ws._exclusive_run():
        assert client.post("/api/year-split/scan", json={"store": "Mail_2027_01"}).status_code == 409


# --- Fake COM objects -------------------------------------------------------

NO_DATE = datetime(4501, 1, 1, tzinfo=timezone.utc)


def _utc(*args: int) -> datetime:
    """pywin32 labels Outlook's local times as UTC."""
    return datetime(*args, tzinfo=timezone.utc)  # type: ignore[arg-type,misc]


class ComTable:
    def __init__(self, rows: list[dict[str, Any]], unsupported: tuple[str, ...] = ()) -> None:
        self.names = ["EntryID", "Subject", "CreationTime", "LastModificationTime", "MessageClass"]
        self.rows, self.pos, self.broken = rows, 0, False
        self.sorted: Any = None
        outer = self

        class Columns:
            Count = property(lambda _s: len(outer.names))

            def Item(self, i: int) -> Any:
                return SimpleNamespace(Name=outer.names[i - 1])

            def Add(self, name: str) -> None:
                if name in unsupported:
                    raise RuntimeError("unsupported column")
                outer.names.append(name)

        self.Columns = Columns()

    @property
    def EndOfTable(self) -> bool:
        if self.broken:
            raise RuntimeError("table is gone")
        return self.pos >= len(self.rows)

    def Sort(self, column: str, descending: bool) -> None:
        self.sorted = (column, descending)

    def GetArray(self, count: int) -> Any:
        part = self.rows[self.pos : self.pos + count]
        self.pos += len(part)
        return tuple(tuple(r.get(n) for n in self.names) for r in part)


class ComFolders(list):
    def __init__(self, parent: "ComFolder") -> None:
        super().__init__()
        self.parent = parent

    def Add(self, name: str) -> "ComFolder":
        return ComFolder(name, self.parent)


class ComFolder:
    def __init__(self, name: str, parent: Any = None, kind: int = 0, rows: Any = ()) -> None:
        self.Name, self.DefaultItemType, self.EntryID = name, kind, f"E{id(self)}"
        self.Folders = ComFolders(self)
        self.rows, self.tables, self.items = list(rows), [], []
        if parent is not None:
            parent.Folders.append(self)

    def GetTable(self) -> ComTable:
        self.tables.append(ComTable(self.rows))
        return self.tables[-1]


class ComStore:
    def __init__(self, name: str, defaults: dict[int, ComFolder] | None = None, path: str = "") -> None:
        self.DisplayName, self.StoreID, self.FilePath = name, f"S:{name}", path
        self.root = ComFolder(name)
        self.defaults = defaults or {}

    def GetRootFolder(self) -> ComFolder:
        return self.root

    def GetDefaultFolder(self, kind: int) -> ComFolder:
        return self.defaults[kind]

    def GetSearchFolders(self) -> list[Any]:
        raise RuntimeError("not available")


class ComItem:
    def __init__(self, eid: str) -> None:
        self.EntryID = eid

    def Move(self, folder: ComFolder) -> "ComItem":
        folder.items.append(self)
        return self


def _com(*stores: ComStore, **ns_kw: Any) -> tuple[OutlookCOMConnector, SimpleNamespace]:
    ns = SimpleNamespace(
        Stores=list(stores), DefaultStore=stores[0], GetItemFromID=lambda eid, _sid="": ComItem(eid), **ns_kw
    )
    conn = OutlookCOMConnector()
    conn._worker.submit = lambda fn, timeout=30.0: fn(None, ns)  # type: ignore[method-assign]
    return conn, ns


def _row(eid: str, sent: Any, received: Any = NO_DATE, cls: str = "IPM.Note", flags: int = 1) -> dict[str, Any]:
    return {
        "EntryID": eid,
        "Subject": f"s {eid}",
        "MessageClass": cls,
        "SentOn": sent,
        "ReceivedTime": received,
        PR_SENDER_SMTP_ADDRESS: "A@B.C",
        PR_MESSAGE_SIZE: 10,
        PR_MESSAGE_FLAGS: flags,
    }


def _localised_store() -> ComStore:
    store = ComStore("me")
    inbox = ComFolder("Hộp thư đến", store.root)
    ComFolder("Dự án", inbox)
    ComFolder("Giỏ rác XYZ", store.root)
    store.defaults = {6: inbox, 3: store.root.Folders[1]}
    return store


def test_com_rows_become_headers() -> None:
    store = ComStore("me")
    ComFolder(
        "A",
        store.root,
        rows=[
            _row("edge", _utc(2025, 12, 31, 23, 59), _utc(2026, 1, 1, 0, 1)),
            _row("none", NO_DATE),
            _row("signed", None, _utc(2026, 1, 1), cls="IPM.Note.SMIME"),
            _row("meeting", _utc(2025, 1, 1), cls="IPM.Schedule.Meeting.Request"),
            _row("draft", _utc(2025, 1, 1), flags=8 | 1),
        ],
    )
    conn, _ = _com(store)
    headers, more = conn.iter_folder_headers("me", "a", 0, 100)
    assert more is False
    # Local time is kept as is, whatever the time zone of this machine
    assert [(h.entry_id, h.sent_at, h.received_at) for h in headers] == [
        ("edge", "2025-12-31T23:59:00", "2026-01-01T00:01:00"),
        ("none", "", ""),
        ("signed", "", "2026-01-01T00:00:00"),
    ]
    first = headers[0]
    assert (first.store_id, first.folder_path, first.sender_email, first.size_bytes) == ("S:me", "A", "a@b.c", 10)


def test_com_paging_reuses_the_table_and_survives_losing_it() -> None:
    store = ComStore("me")
    folder = ComFolder("A", store.root, rows=[_row(str(i), _utc(2025, 1, 1)) for i in range(25)])
    conn, _ = _com(store)

    def read_all(break_at: int = -1) -> list[str]:
        ids, start, more = [], 0, True
        while more:
            if start == break_at:
                folder.tables[-1].broken = True
            headers, more = conn.iter_folder_headers("me", "A", start, 10)
            ids += [h.entry_id for h in headers]
            start += 10
        return ids

    expected = [str(i) for i in range(25)]
    assert read_all() == expected and len(folder.tables) == 1
    assert folder.tables[0].sorted == ("[ReceivedTime]", False)
    assert read_all(break_at=10) == expected and len(folder.tables) == 3
    assert conn._header_cursor is None


def test_com_missing_date_column_is_an_error_not_undated_mail(monkeypatch: pytest.MonkeyPatch) -> None:
    store = ComStore("me")
    folder = ComFolder("A", store.root, rows=[_row("1", _utc(2025, 1, 1))])
    monkeypatch.setattr(folder, "GetTable", lambda: ComTable(folder.rows, unsupported=("SentOn",)))
    with pytest.raises(RuntimeError, match="unsupported"):
        _com(store)[0].iter_folder_headers("me", "A", 0, 10)
    # Optional columns may be missing
    monkeypatch.setattr(folder, "GetTable", lambda: ComTable(folder.rows, unsupported=(PR_MESSAGE_SIZE,)))
    assert _com(store)[0].iter_folder_headers("me", "A", 0, 10)[0][0].size_bytes == 0


def test_com_folder_list_skips_special_folders(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(outlook_year_split, "WALK_BATCH_SIZE", 2)
    store = _localised_store()
    ComFolder("In trash", store.root.Folders[1])
    ComFolder("Drafts", store.root)  # found by name only
    ComFolder("Calendar", store.root, kind=1)
    projects = ComFolder("P", store.root)
    ComFolder("Drafts", projects)  # an ordinary folder that happens to have this name
    ComFolder("Q/A", projects)
    ComFolder("Trash", ComFolder("[Gmail]", store.root))
    conn, _ = _com(store)
    assert conn.list_mail_folders("me") == [
        "Hộp thư đến",
        "Hộp thư đến/Dự án",
        "P",
        "P/Drafts",
        "P/Q%2FA",
        "[Gmail]",
    ]


def test_com_localised_inbox_round_trip() -> None:
    store, pst = _localised_store(), ComStore("P25")
    inbox = store.root.Folders[0]
    inbox.rows = [_row("1", _utc(2025, 1, 1))]
    inbox.Folders[0].rows = [_row("2", _utc(2025, 1, 1))]
    conn, _ = _com(store, pst)
    for path, expected in (("Inbox", "Inbox"), ("Hộp thư đến/Dự án", "Inbox/Dự án")):
        header = conn.iter_folder_headers("me", path, 0, 10)[0][0]
        assert header.archive_path == expected
        mail = MailMessage(entry_id=header.entry_id, store_id=header.store_id)
        _, new_sid, _ = conn.move_mail(mail, "P25", header.archive_path, ActionConfig())
        conn.restore_moved_mail(header.entry_id, new_sid, header.store_id, header.folder_path)
    assert [f.Name for f in pst.root.Folders] == ["Inbox"]
    assert [i.EntryID for i in pst.root.Folders[0].items] == ["1"]
    assert [i.EntryID for i in inbox.items] == ["1"]
    assert [i.EntryID for i in inbox.Folders[0].items] == ["2"]
    assert len(store.root.Folders) == 2  # nothing new was created in the mailbox


def test_com_restore_to_nested_folder_or_fail() -> None:
    store, pst = ComStore("me"), ComStore("P25")
    deep = ComFolder("Q/A", ComFolder("P", store.root))
    conn, ns = _com(store, pst)
    conn.restore_moved_mail("1", pst.StoreID, store.StoreID, "P/Q%2FA")
    assert [i.EntryID for i in deep.items] == ["1"]
    ns.Stores.remove(store)
    for store_id in (store.StoreID, ""):
        with pytest.raises(ValueError, match="not open"):
            conn.restore_moved_mail("1", pst.StoreID, store_id, "P/Q%2FA")
    assert len(deep.items) == 1


def test_com_attach_existing_never_creates_or_renames(tmp_path: Path) -> None:
    pst = tmp_path / "file.pst"
    store = ComStore("me")
    added: list[str] = []
    conn, ns = _com(store)

    def add_store(path: str) -> None:
        added.append(path)
        ns.Stores.append(ComStore("Own name", path=path))

    ns.AddStore = add_store
    with pytest.raises(FileNotFoundError):
        conn.attach_existing_store(str(pst))
    assert added == []
    pst.write_bytes(b"x")
    for _ in range(2):
        info = conn.attach_existing_store(str(pst), fallback_name="Other")
        assert (info.name, info.store_id) == ("Own name", "S:Own name")
    assert added == [str(pst)] and ns.Stores[1].root.Name == "Own name"


def test_old_records_still_restore_through_the_new_path(tmp_path: Path) -> None:
    """Rule runs recorded before this feature use the same undo."""
    ws, fake = _ws(tmp_path)
    fake.add_mail("a", "2025-01-01", store="Work", folder="Root/A")
    summary = ExecutionRunSummary(
        run_id="run_1", timestamp="2026-01-01", connector="outlook_com", source_folder="Inbox",
        active_store="Work", total_scanned=1, total_moved=1,
        records=[
            ExecutionMoveRecord(
                run_id="run_1", old_entry_id="x", old_store_id="id:me@c.com", old_folder_path="Inbox",
                new_entry_id="a", new_store_id="id:Work", new_folder_path="Root/A",
            )
        ],
    )  # fmt: skip
    ws.audit.save_run(summary)
    assert ws.undo_run("run_1")["restored"] == 1
    assert fake.where() == {"a": ("me@c.com", "Inbox")}


def _read(conn: Any, store: str, path: str, limit: int = 100) -> FolderReader:
    reader = FolderReader(conn, store, path, limit, conn.list_mail_folders)
    reader.start()
    assert reader.finished.wait(5)
    return reader


def test_com_mail_list_reads_any_folder_of_a_pst() -> None:
    pst = ComStore("P25")  # a PST without an Inbox

    def at(eid: str, month: int) -> dict[str, Any]:
        return _row(eid, _utc(2025, month, 1), _utc(2025, month, 1))

    team = ComFolder("Team", pst.root, rows=[at("3", 3), at("1", 1)])  # the fake table does not sort
    ComFolder("Q/A", team, rows=[at("2", 2)])
    ComFolder("Sent Items", pst.root, rows=[at("9", 9)])
    conn, _ = _com(ComStore("me"), pst)

    reader = _read(conn, "P25", "*")
    assert [(m.entry_id, m.folder_path) for m in reader.mails()] == [
        ("3", "Team"),
        ("2", "Team/Q%2FA"),
        ("1", "Team"),
    ]
    assert reader.progress() == {"done": 2, "total": 2, "finished": True, "error": ""}
    assert [m.entry_id for m in _read(conn, "P25", "*", limit=1).mails()] == ["3"]
    assert [m.entry_id for m in _read(conn, "P25", "Team/Q%2FA/*").mails()] == ["2"]
    assert "'Gone' not found" in _read(conn, "P25", "Gone/*").progress()["error"]
    assert [m.entry_id for m in conn.fetch_mails("P25", "Team/Q%2FA")] == ["2"]
    with pytest.raises(ValueError, match="not found"):
        conn.fetch_mails("P25", "Gone")


def test_state_names_the_chosen_source_even_without_an_inbox(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    pst = next(s for s in fake.list_stores() if s.store_type == "pst")
    cfg = ws.storage_config
    cfg.source_folders = [SourceFolderConfig(store=pst.name, path="*")]
    ws.save_storage(cfg)
    paths = ws.get_full_state()["file_paths"]
    assert (paths["source_store_name"], paths["source_folder_path"]) == (pst.name, "*")
    assert paths["source_file_path"] == pst.file_path


def _same_name_stores() -> tuple[ComStore, ComStore, ComStore]:
    def one(eid: str) -> list[dict[str, Any]]:
        return [_row(eid, _utc(2025, 1, 1), _utc(2025, 1, 1))]

    me = ComStore("me")
    me.defaults[6] = ComFolder("Inbox", me.root, rows=one("main"))
    first = ComStore("Outlook Data File", path="D:\\a\\Old.pst")
    first.StoreID = "S:1"
    ComFolder("Team", first.root, rows=one("old"))
    second = ComStore("Outlook Data File", path="D:\\a\\New.pst")
    second.StoreID = "S:2"
    second.defaults[6] = ComFolder("Inbox", second.root, rows=one("new"))
    return me, first, second


def test_com_pst_files_with_the_same_name_are_told_apart_by_path() -> None:
    conn, _ = _com(*_same_name_stores())
    assert [m.entry_id for m in _read(conn, "D:\\a\\Old.pst", "*").mails()] == ["old"]
    assert [m.entry_id for m in conn.fetch_mails("D:\\a\\New.pst", "Inbox")] == ["new"]
    assert [e["store"] for e in conn.list_source_folders()] == ["me", "D:\\a\\New.pst"]
    # Never another mailbox's mail without saying so
    with pytest.raises(ValueError, match="2 Outlook data files are named"):
        conn.fetch_mails("Outlook Data File", "Inbox")


def test_com_unreadable_store_is_an_error_not_an_empty_list(monkeypatch: pytest.MonkeyPatch) -> None:
    store = ComStore("P")
    folder = ComFolder("A", store.root)

    def broken() -> Any:
        raise RuntimeError("table refused")

    monkeypatch.setattr(folder, "GetTable", broken)
    assert "could not be read. A:" in _read(_com(store)[0], "P", "*").progress()["error"]


def test_source_chosen_by_path_survives_a_reload(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_store("Same A", path="D:\\a\\Old.pst")
    cfg = ws.storage_config
    cfg.source_folders = [SourceFolderConfig(store="D:\\a\\Old.pst", path="*")]
    ws.save_storage(cfg)
    for _ in range(2):
        paths = ws.get_full_state(force_refresh_mails=True)["file_paths"]
        assert (paths["source_store_name"], paths["source_folder_path"]) == ("D:\\a\\Old.pst", "*")
        assert paths["source_file_path"] == "D:\\a\\Old.pst"


def test_large_source_is_read_in_the_background(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source_reader, "FIRST_RESULT_WAIT_S", 0.05)
    ws, fake = _ws(tmp_path)
    for i in range(8):
        fake.add_mail(f"m{i}", "", f"2026-01-0{i + 1} 10:00", folder=f"T/F{i}", store="Work")
    gate = threading.Event()
    real, walks = fake.read_mail_folders, []

    def read(store: str, paths: list[str], limit: int) -> Any:
        if "T/F7" in paths:
            assert gate.wait(5)
        return real(store, paths, limit)

    monkeypatch.setattr(fake, "read_mail_folders", read)
    real_list = fake.list_mail_folders
    monkeypatch.setattr(fake, "list_mail_folders", lambda s: (walks.append(s), real_list(s))[1])
    cfg = ws.storage_config
    cfg.source_folders = [SourceFolderConfig(store="Work", path="T/*")]
    ws.save_storage(cfg)

    first = ws.get_full_state()
    assert first["source_progress"]["finished"] is False
    assert first["source_progress"]["total"] == 8
    gate.set()
    assert ws._reader is not None and ws._reader.finished.wait(5)
    # Following the progress starts nothing anew and returns the rest
    last = ws.get_edit_state()
    assert last["source_progress"]["finished"] is True
    assert [m["entry_id"] for m in last["mails"]] == [f"m{i}" for i in range(7, -1, -1)]
    assert walks == ["Work"]


def test_switching_the_source_does_not_check_the_stores_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_mail("a", "", "2026-01-01 10:00", folder="T", store="Work")
    ws.get_full_state()
    calls: list[str] = []
    monkeypatch.setattr(fake, "list_stores", lambda: calls.append("stores"))
    cfg = ws.storage_config
    cfg.source_folders = [SourceFolderConfig(store="Work", path="T")]
    ws.save_storage(cfg)
    assert [m["entry_id"] for m in ws.get_edit_state()["mails"]] == ["a"]
    assert calls == []


def test_leaving_a_large_source_stops_reading_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source_reader, "FIRST_RESULT_WAIT_S", 0.05)
    ws, fake = _ws(tmp_path)
    fake.add_mail("main", "", "2026-01-01 10:00")
    for i in range(6):
        fake.add_mail(f"m{i}", "", "2026-01-01 10:00", folder=f"F{i}", store="Work")
    gate, reads = threading.Event(), []

    def read(store: str, paths: list[str], limit: int) -> Any:
        reads.append(paths)
        assert gate.wait(5)
        return [], []

    monkeypatch.setattr(fake, "read_mail_folders", read)
    cfg = ws.storage_config
    cfg.source_folders = [SourceFolderConfig(store="Work", path="*")]
    ws.save_storage(cfg)
    ws.get_full_state()
    reader = ws._reader
    assert reader is not None

    cfg = ws.storage_config
    cfg.source_folders = [SourceFolderConfig(store="me@c.com", path="Inbox")]
    ws.save_storage(cfg)
    state = ws.get_edit_state()
    assert [m["entry_id"] for m in state["mails"]] == ["main"]
    assert state["source_progress"] is None
    gate.set()
    assert reader.finished.wait(5)
    assert len(reads) == 1


def _use_source(ws: Any, store: str, path: str) -> None:
    cfg = ws.storage_config
    cfg.source_folders = [SourceFolderConfig(store=store, path=path)]
    ws.save_storage(cfg)


def test_slow_single_folder_does_not_block_edits_or_leaving(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source_reader, "FIRST_RESULT_WAIT_S", 0.05)
    ws, fake = _ws(tmp_path)
    fake.add_mail("main", "", "2026-01-01 10:00")
    for name in ("Big", "Skipped"):
        fake.add_mail(name, "", "2026-01-01 10:00", folder=name, store="Work")
    ws.get_full_state()
    gate, reads, real = threading.Event(), [], fake.fetch_mails

    def fetch(**kw: Any) -> Any:
        reads.append(kw["source_path"])
        if kw["source_path"] == "Big":
            assert gate.wait(5)
        return real(**kw)

    monkeypatch.setattr(fake, "fetch_mails", fetch)
    _use_source(ws, "Work", "Big")
    state = ws.get_edit_state()  # returns although Outlook is still reading
    assert state["mails"] == [] and state["source_progress"]["finished"] is False
    _use_source(ws, "Work", "Skipped")
    ws.get_edit_state()
    _use_source(ws, "me@c.com", "Inbox")
    ws.get_edit_state()
    reader = ws._reader
    gate.set()
    assert reader is not None and reader.finished.wait(5)
    state = ws.get_edit_state()
    assert [m["entry_id"] for m in state["mails"]] == ["main"]
    assert state["source_progress"] is None
    assert reads == ["Big", "Inbox"]  # the folder left before its turn was never read


def test_unreadable_folder_is_reported_and_edits_stay_fast(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, fake = _ws(tmp_path)

    def fetch(**kw: Any) -> Any:
        raise RuntimeError("PST is damaged")

    monkeypatch.setattr(fake, "fetch_mails", fetch)
    assert any("PST is damaged" in w for w in ws.get_full_state()["warnings"])
    calls: list[str] = []
    monkeypatch.setattr(fake, "list_stores", lambda: calls.append("stores"))
    state = ws.get_edit_state()
    assert sum("PST is damaged" in w for w in state["warnings"]) == 1
    assert calls == []


def test_mail_bodies_are_loaded_in_the_background(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source_reader, "FIRST_RESULT_WAIT_S", 0.05)
    gate, loaded = threading.Event(), []

    def load(batch: list[Any]) -> None:
        loaded.extend(m.entry_id for m in batch)
        assert gate.wait(5)
        raise RuntimeError("Outlook is busy")

    mails = [type("M", (), {"entry_id": str(i)})() for i in range(12)]
    loader = source_reader.DetailsLoader(load)
    loader.want(mails)
    assert loader.busy and loaded == ["0", "1", "2", "3", "4"]
    loader.want(mails[10:])  # another source: the other waiting mails are not opened
    gate.set()
    assert loader._idle.wait(5)
    assert loaded[5:] == ["10", "11"]
    loader.want(mails[10:])
    assert not loader.busy  # failed ones are only tried again on refresh
    loader.retry_failed()
    loader.want(mails[10:])
    assert loader._idle.wait(5) and loaded[7:] == ["10", "11"]


def test_folders_are_created_in_one_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    store = ComStore("New")
    old = ComFolder("Team", store.root)
    conn, _ = _com(store)
    listed: list[str] = []
    real_iter = ComFolders.__iter__
    monkeypatch.setattr(ComFolders, "__iter__", lambda self: (listed.append(self.parent.Name), real_iter(self))[1])
    paths = ["team/A", "Team/B", "Team/A/X", "Inbox", "Cost%2FTax"]
    assert conn.ensure_folder_paths("New", paths) == paths
    assert sorted(listed) == ["A", "New", "Team"]  # each folder's subfolders are read once
    monkeypatch.undo()
    assert [f.Name for f in store.root.Folders] == ["Team", "Inbox", "Cost/Tax"]
    assert [f.Name for f in old.Folders] == ["A", "B"]
    conn.ensure_folder_paths("New", paths)
    assert len(store.root.Folders) == 3 and len(old.Folders) == 2


def test_tree_stays_editable_while_import_creates_folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, fake = _ws(tmp_path)
    entered, gate = threading.Event(), threading.Event()
    real = fake.ensure_folder_path

    def ensure(*args: Any, **kw: Any) -> str:
        entered.set()
        assert gate.wait(5)
        return real(*args, **kw)

    monkeypatch.setattr(fake, "ensure_folder_path", ensure)
    job = threading.Thread(target=ws.apply_import, args=("schema_version: 1\ntree:\n  A: {}\n",))
    job.start()
    try:
        assert entered.wait(5)
        assert ws.lock.acquire(timeout=1)  # RLock: another thread holding it would time out here
        ws.lock.release()
        assert not ws._may_read.is_set()  # background reading waits
    finally:
        gate.set()
        job.join(5)
    assert ws._may_read.is_set()


def test_import_is_kept_when_folders_cannot_be_created(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, fake = _ws(tmp_path)
    monkeypatch.setattr(fake, "ensure_folder_path", lambda *a, **k: (_ for _ in ()).throw(TimeoutError("busy")))
    res = ws.apply_import("schema_version: 1\ntree:\n  A: {}\n")
    assert res["provision_error"] == "busy"
    assert [n.name for n in ws.personal_doc.tree] == ["A"]


def test_move_target_is_looked_up_again_after_a_failure() -> None:
    store = ComStore("New")
    conn, ns = _com(store)
    ids = ("a", "b")
    for eid in ids:
        conn.move_mail(MailMessage(entry_id=eid), "New", "T", ActionConfig())
    first = store.root.Folders[0]
    assert [i.EntryID for i in first.items] == ["a", "b"]
    store.root.Folders.clear()
    good = ns.GetItemFromID
    ns.GetItemFromID = lambda *_a: (_ for _ in ()).throw(RuntimeError("gone"))
    with pytest.raises(RuntimeError):
        conn.move_mail(MailMessage(entry_id="c"), "New", "T", ActionConfig())
    ns.GetItemFromID = good
    conn.move_mail(MailMessage(entry_id="d"), "New", "T", ActionConfig())
    assert [i.EntryID for i in store.root.Folders[0].items] == ["d"]


def test_scan_keeps_the_year_of_the_source_file_and_never_suggests_the_source(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_store("store-2025")
    fake.add_store("Mail_2024_01")
    for year in (2024, 2025):
        fake.add_mail(str(year), f"{year}-05-01", folder="T", store="store-2025")
    job_id = ws.year_split.start_scan("store-2025")
    _wait(ws, job_id)
    years = {y["year"]: y for y in ws.year_split.get_job(job_id).public()["result"]["years"]}
    assert years[2025]["already_in_place"] is True and years[2025]["suggested_store"] is None
    assert years[2024]["already_in_place"] is False and years[2024]["suggested_store"] == "Mail_2024_01"


def _years(ws: Any, store: str = "me@c.com") -> dict[int, dict[str, Any]]:
    job_id = ws.year_split.start_scan(store)
    _wait(ws, job_id)
    return {y["year"]: y for y in ws.year_split.get_job(job_id).public()["result"]["years"]}


def test_new_files_are_found_again_while_outlook_shows_its_default_name(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_mail("a", "2024-01-01")
    path = str(tmp_path / "Mail_2024_01.pst")
    fake.add_store("Outlook Data File", path=path)
    year = _years(ws)[2024]
    assert (year["suggested_store"], year["suggested_path"]) == ("Outlook Data File", path)


def test_closed_file_of_the_year_is_opened_instead_of_creating_another(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_mail("a", "2024-01-01")
    path = tmp_path / "Mail_2024_01.pst"
    path.write_bytes(b"old")
    year = _years(ws)[2024]
    assert year["suggested_store"] is None
    assert year["suggested_new"] == {"name": "Mail_2024_01", "path": str(path), "exists": True}
    assert ws.year_split.open_store(str(path))["file_path"] == str(path)
    assert fake.created == []


def test_targets_with_the_same_name_are_told_apart_by_file() -> None:
    def pst(name: str, path: str) -> StoreHealthInfo:
        return StoreHealthInfo(name=name, store_type="pst", file_path=path)

    stores = [pst("Outlook Data File", "D:\\a\\Mail_2023_01.pst"), pst("Outlook Data File", "D:\\a\\Mail_2024_01.pst")]
    require = year_split.YearSplitManager._require_store
    assert require(stores, "d:\\A\\mail_2024_01.PST") is stores[1]
    with pytest.raises(ValueError, match="2 open stores"):
        require(stores, "Outlook Data File")
    assert year_split.store_address(stores[1], stores) == stores[1].file_path
    assert year_split.store_address(pst("Mail_2024_01", "x"), stores) == "Mail_2024_01"


def test_splitting_again_reuses_the_files_even_when_outlook_keeps_one_name_for_all(tmp_path: Path) -> None:
    source = ComStore("store-2026", path="D:\\a\\store-2026.pst")
    source.StoreID = "S:source"
    ComFolder("Team", source.root, rows=[_row("m23", _utc(2023, 5, 1)), _row("m24", _utc(2024, 5, 1))])
    conn, ns = _com(source)
    ns.Accounts = SimpleNamespace(Count=0)

    def add_store(path: str, _kind: int) -> None:
        Path(path).write_bytes(b"new")
        store = ComStore("Outlook Data File", path=path)  # naming it fails: no PropertyAccessor
        store.StoreID = f"S:{path}"
        ns.Stores.append(store)

    ns.AddStoreEx = add_store
    ComStore.ExchangeStoreType = 3  # type: ignore[attr-defined]
    conn.list_stores = lambda: [  # type: ignore[method-assign]
        StoreHealthInfo(name=s.DisplayName, store_id=s.StoreID, file_path=s.FilePath, store_type="pst")
        for s in ns.Stores
    ]
    ws = WorkspaceManager(tmp_path / "data", mode="real")
    ws._outlook = conn
    cfg = ws.storage_config
    cfg.store_policy.base_dir = str(tmp_path)
    cfg.store_policy.active_store = StoreRef(name="store-2026", path=source.FilePath)
    ws.save_storage(cfg)

    job_id = ws.year_split.start_scan("store-2026")
    _wait(ws, job_id)
    targets = {}
    for y in ws.year_split.get_job(job_id).public()["result"]["years"]:
        new = y["suggested_new"]
        targets[str(y["year"])] = ws.year_split.create_store(y["year"], new["name"], new["path"])["file_path"].lower()
    move_id = ws.year_split.start_move(job_id, targets)
    _wait(ws, move_id)
    result = ws.year_split.get_job(move_id).public()["result"]
    assert result["moved"] == 2 and result["errors"] == []
    by_file = {Path(s.FilePath).stem: s for s in ns.Stores}
    for year in ("2023", "2024"):
        team = by_file[f"Mail_{year}_01"].root.Folders[0]
        assert (team.Name, [i.EntryID for i in team.items]) == ("Team", [f"m{year[2:]}"])

    again = _years(ws, "store-2026")
    assert {y: Path(v["suggested_path"]).stem for y, v in again.items()} == {2023: "Mail_2023_01", 2024: "Mail_2024_01"}


@pytest.mark.parametrize("path", ["Inbox", "*"])
def test_mails_stay_listed_while_the_source_is_read_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_mail("old", "", "2026-01-01 10:00")
    _use_source(ws, "me@c.com", path)
    assert [m["entry_id"] for m in ws.get_full_state()["mails"]] == ["old"]

    monkeypatch.setattr(source_reader, "FIRST_RESULT_WAIT_S", 0.05)
    gate = threading.Event()
    for name in ("fetch_mails", "read_mail_folders"):
        def slow(*a: Any, _real: Any = getattr(fake, name), **kw: Any) -> Any:
            assert gate.wait(5)
            return _real(*a, **kw)

        monkeypatch.setattr(fake, name, slow)
    fake._mails.pop("old")
    fake.add_mail("new", "", "2026-01-02 10:00")
    ws.invalidate_inbox_cache()  # as after moving mail or changing settings
    state = ws.get_full_state(force_refresh_mails=True)
    assert [m["entry_id"] for m in state["mails"]] == ["old"]
    assert state["source_progress"]["finished"] is False
    gate.set()
    assert ws._reader is not None and ws._reader.finished.wait(5)
    assert [m["entry_id"] for m in ws.get_edit_state()["mails"]] == ["new"]  # then only what is really there


def test_busy_outlook_keeps_the_last_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_mail("a", "", "2026-01-01 10:00")
    ws.get_full_state()

    def busy(*_a: Any, **_k: Any) -> Any:
        raise TimeoutError("Outlook is busy")

    for broken in ("get_status", "list_stores"):
        ws.invalidate_inbox_cache()
        with monkeypatch.context() as m:
            m.setattr(fake, broken, (lambda: {"connected": False, "busy": True}) if broken == "get_status" else busy)
            state = ws.get_full_state(force_refresh_mails=True)
        assert state["status"]["connected"] and [x["entry_id"] for x in state["mails"]] == ["a"]
        assert "busy" in state["warnings"][0]


def test_failed_reading_keeps_the_mails_read_before(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_mail("a", "", "2026-01-01 10:00")
    ws.get_full_state()
    monkeypatch.setattr(fake, "fetch_mails", lambda **_k: (_ for _ in ()).throw(RuntimeError("PST is locked")))
    state = ws.get_full_state(force_refresh_mails=True)
    assert [m["entry_id"] for m in state["mails"]] == ["a"]
    assert any("PST is locked" in w for w in state["warnings"])
