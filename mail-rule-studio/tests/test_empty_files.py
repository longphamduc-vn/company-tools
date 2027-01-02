"""Clean Up: closing empty PST files and moving them to the Recycle Bin."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from test_cleanup import _folder
from test_year_split import NO_DATE, ComStore, _com, _row, _wait, _ws

from mail_rule_studio.core import cleanup as cleanup_module
from mail_rule_studio.core import recycle_bin
from mail_rule_studio.core.cleanup import CleanupManager
from mail_rule_studio.core.models import SourceFolderConfig, StoreRef


def _run(ws: Any, job_id: str) -> dict[str, Any]:
    _wait(ws, job_id)
    job = ws.year_split.get_job(job_id).public()
    assert job["status"] == "done", job
    return job["result"]


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any, CleanupManager, list[str]]:
    monkeypatch.setattr(cleanup_module, "RECYCLE_WAIT_S", 0)
    ws, fake = _ws(tmp_path)
    for name in ("Empty", "Empty2", "Full", "Source"):
        fake.add_store(name)
    fake.add_mail("m", "2024-01-01", folder="A", store="Full")
    cfg = ws.storage_config
    cfg.source_folders = [SourceFolderConfig(store="Source", path="Inbox")]
    cfg.archive_stores = [StoreRef(name="Empty", path="D:\\none\\Empty.pst"), StoreRef(name="Full", path="D:\\none\\Full.pst")]
    ws.save_storage(cfg)
    recycled: list[str] = []
    fake.recycle_store_file = recycled.append
    return ws, fake, CleanupManager(ws), recycled


def test_only_unused_empty_files_are_offered(setup: Any) -> None:
    ws, _, cleanup, recycled = setup
    files = {f["name"]: f for f in _run(ws, cleanup.start_find_empty_files())["files"]}
    assert {n for n, f in files.items() if f["empty"]} == {"Empty", "Empty2"}
    assert "New mail" in files["Work"]["note"] and "source" in files["Source"]["note"] and "'A'" in files["Full"]["note"]
    assert "me@c.com" not in files and recycled == []


def test_chosen_files_are_closed_and_recycled(setup: Any) -> None:
    ws, fake, cleanup, recycled = setup
    scan = cleanup.start_find_empty_files()
    _run(ws, scan)
    for paths in ([], ["D:\\none\\Full.pst"], ["D:\\none\\Work.pst"]):
        with pytest.raises(ValueError, match="empty in this check"):
            cleanup.start_remove_files(scan, paths)
    fake.add_mail("late", "2024-01-01", folder="B", store="Empty2")  # arrives after the check
    done = _run(ws, cleanup.start_remove_files(scan, ["D:\\none\\Empty.pst", "D:\\none\\Empty2.pst"]))
    assert done["removed"] == recycled == ["D:\\none\\Empty.pst"]
    assert len(done["errors"]) == 1 and "'B'" in done["errors"][0]
    assert "Empty" not in fake._stores and "Empty2" in fake._stores and "late" in fake._mails
    assert [a.name for a in ws.storage_config.archive_stores] == ["Full"]


def test_file_that_became_the_target_stays(setup: Any) -> None:
    ws, fake, cleanup, recycled = setup
    scan = cleanup.start_find_empty_files()
    _run(ws, scan)
    cfg = ws.storage_config
    cfg.store_policy.active_store = StoreRef(name="Empty", path="D:\\none\\Empty.pst")
    ws.save_storage(cfg)
    done = _run(ws, cleanup.start_remove_files(scan, ["D:\\none\\Empty.pst"]))
    assert done["removed"] == recycled == [] and "New mail" in done["errors"][0] and "Empty" in fake._stores


def test_locked_file_is_reported_and_can_be_tried_again(setup: Any) -> None:
    ws, fake, cleanup, recycled = setup

    def locked(_path: str) -> None:
        raise recycle_bin.RecycleError("still in use")

    fake.recycle_store_file = locked
    scan = cleanup.start_find_empty_files()
    _run(ws, scan)
    job = cleanup.start_remove_files(scan, ["D:\\none\\Empty.pst", "D:\\none\\Empty2.pst"])
    done = _run(ws, job)
    assert done["removed"] == [] and [f["reason"] for f in done["left"]] == ["still in use"] * 2
    fake.recycle_store_file = recycled.append
    fake.add_store("Empty2")  # the user opened it again
    done = cleanup.retry_recycle(job)
    assert done["removed"] == recycled == ["D:\\none\\Empty.pst"] and done["left"] == []
    assert "opened in Outlook again" in done["errors"][0]


def test_sandbox_never_touches_the_disk(tmp_path: Path) -> None:
    from mail_rule_studio.connectors.sandbox import SandboxConnector

    path = tmp_path / "Mail.pst"
    path.write_bytes(b"real")
    SandboxConnector().recycle_store_file(str(path))
    assert path.exists()


def _outlook() -> tuple[Any, Any, ComStore, list[Any]]:
    main, old = ComStore("me"), ComStore("Old")
    for store in (main, old):
        store.root = _folder(store.DisplayName, SimpleNamespace(Folders=[]))
    conn, ns = _com(main, old)
    ns.Accounts = [SimpleNamespace(DeliveryStore=main), SimpleNamespace()]
    closed: list[Any] = []
    ns.RemoveStore = closed.append
    return conn, ns, old, closed


@pytest.mark.parametrize("kind", [0, 1])
def test_outlook_file_with_any_item_is_not_closed(kind: int) -> None:
    conn, _, old, closed = _outlook()
    deleted = _folder("Deleted Items", old.root)
    _folder("Calendar", deleted, [_row("1", NO_DATE, cls="IPM.Appointment")], kind=kind)
    assert "Deleted Items/Calendar" in conn.find_store_use("Old", lambda: False)
    with pytest.raises(ValueError, match="1 item"):
        conn.detach_empty_store("Old")
    assert closed == []


def test_outlook_closes_an_empty_file_but_not_one_that_receives_mail() -> None:
    conn, ns, old, closed = _outlook()
    _folder("Deep", _folder("A", old.root))
    assert conn.find_store_use("Old", lambda: False) == ""
    assert "default" in conn.find_store_use("me", lambda: False)
    ns.Accounts.append(SimpleNamespace(DeliveryStore=old))
    with pytest.raises(ValueError, match="delivers"):
        conn.detach_empty_store("Old")
    ns.Accounts.pop()
    conn.detach_empty_store("Old")
    assert closed == [old.root]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_file_stays_when_it_would_not_reach_the_recycle_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "Mail.pst"
    path.write_bytes(b"x")
    monkeypatch.setattr(recycle_bin, "_bin_problem", lambda _p: "The Recycle Bin is turned off for its drive.")
    with pytest.raises(recycle_bin.RecycleError, match="turned off"):
        recycle_bin.recycle_file(str(path))
    assert path.exists()
