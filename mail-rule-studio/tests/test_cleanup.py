"""Clean Up: folder sizes, and removal of empty folders only."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from test_year_split import NO_DATE, ComFolder, ComFolders, ComStore, _com, _row, _utc, _wait, _ws

from mail_rule_studio.core.cleanup import CleanupManager, summarise
from mail_rule_studio.core.models import FolderStat, StoreRef


class Items(list):
    Count = property(len)


class Folders(ComFolders):
    Count = property(len)


def _folder(name: str, parent: Any, rows: Any = (), kind: int = 0) -> ComFolder:
    folder = ComFolder(name, parent, kind=kind, rows=rows)
    folder.Folders = Folders(folder)
    folder.Items = Items(rows)  # type: ignore[attr-defined]

    def delete() -> None:
        parent.Folders.remove(folder)

    folder.Delete = delete  # type: ignore[attr-defined]
    return folder


def _real() -> tuple[Any, ComStore, dict[str, ComFolder]]:
    store = ComStore("Old")
    f: dict[str, ComFolder] = {}
    f["deleted"] = _folder("Deleted Items", store.root)
    f["gone"] = _folder("gone", f["deleted"])
    f["team"] = _folder("Team", store.root)
    f["mail"] = _folder("A/B", f["team"], [_row("1", _utc(2024, 1, 1), _utc(2024, 1, 2)), _row("2", _utc(2025, 1, 1), _utc(2025, 1, 2))])
    f["empty"] = _folder("Empty", f["team"])
    f["deep"] = _folder("Deep", f["empty"])
    f["calendar"] = _folder("Calendar", store.root, kind=1)
    f["meeting"] = _folder("Meetings", store.root, [_row("3", NO_DATE, cls="IPM.Schedule.Meeting.Request")])
    conn, ns = _com(store)
    by_id = {x.EntryID: x for x in f.values()}
    ns.GetFolderFromID = lambda eid, _sid="": by_id[eid]
    return conn, store, f


def test_outlook_folders_are_listed_and_measured() -> None:
    conn, _, _ = _real()
    folders = conn.list_all_folders("Old")
    for folder in folders:
        conn.measure_folder("Old", folder, lambda: False)
    rows = {r["path"]: r for r in summarise(folders, removable=True)}
    team = rows["Team"]
    assert (team["items"], team["total_items"], team["total_bytes"]) == (0, 2, 20)
    assert (team["oldest"][:10], team["newest"][:10]) == ("2024-01-02", "2025-01-02")
    assert rows["Team/A%2FB"]["items"] == 2
    # Items that are not mail count too, and nothing Outlook needs is offered
    assert {p for p, r in rows.items() if r["empty"]} == {"Team/Empty", "Team/Empty/Deep"}
    assert "Deleted Items" in rows["Deleted Items/gone"]["note"]
    assert rows["Calendar"]["note"] == "Not a mail folder."


def test_outlook_folder_is_only_deleted_when_it_is_empty_right_then() -> None:
    conn, _, f = _real()
    stats = {s.path: s for s in conn.list_all_folders("Old")}
    with pytest.raises(ValueError, match="subfolders"):
        conn.remove_empty_folder("Old", stats["Team/Empty"])
    with pytest.raises(ValueError, match="no longer empty"):
        conn.remove_empty_folder("Old", stats["Meetings"])
    with pytest.raises(ValueError, match="Not a mail folder"):
        conn.remove_empty_folder("Old", stats["Calendar"])
    f["deep"].Name = "Renamed"
    with pytest.raises(ValueError, match="renamed"):
        conn.remove_empty_folder("Old", stats["Team/Empty/Deep"])
    f["deep"].Name = "Deep"
    conn.remove_empty_folder("Old", stats["Team/Empty/Deep"])
    conn.remove_empty_folder("Old", stats["Team/Empty"])
    assert [x.Name for x in f["team"].Folders] == ["A/B"]


def test_unreadable_folder_keeps_its_branch() -> None:
    rows = summarise([FolderStat("A"), FolderStat("A/B", error="damaged"), FolderStat("A/C")], removable=True)
    assert [r["path"] for r in rows if r["empty"]] == ["A/C"]


def _scan(ws: Any, cleanup: CleanupManager, store: str) -> tuple[str, dict[str, Any]]:
    job_id = cleanup.start_scan(store)
    _wait(ws, job_id)
    return job_id, ws.year_split.get_job(job_id).public()["result"]


def _empty(result: dict[str, Any]) -> list[str]:
    return sorted(r["path"] for r in result["folders"] if r["empty"])


def test_remove_and_create_again(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_store("Old")
    fake.add_mail("m", "2024-01-01", "2024-01-01 10:00", folder="Team/Used", store="Old")
    for path in ("Team/Empty/Deep", "Team/Late", "Team/Keep"):
        fake.ensure_folder_path("Old", path)
    cleanup = CleanupManager(ws)
    scan_id, result = _scan(ws, cleanup, "Old")
    assert _empty(result) == ["Team/Empty", "Team/Empty/Deep", "Team/Keep", "Team/Late"]
    with pytest.raises(ValueError, match="Not an empty folder"):
        cleanup.start_remove(scan_id, ["Team"])

    fake.add_mail("late", "2024-01-01", folder="Team/Late", store="Old")  # arrives after the scan
    job_id = cleanup.start_remove(scan_id, ["Team/Empty", "Team/Late"])
    _wait(ws, job_id)
    done = ws.year_split.get_job(job_id).public()["result"]
    assert done["removed"] == ["Team/Empty/Deep", "Team/Empty"]
    assert len(done["errors"]) == 1 and "no longer empty" in done["errors"][0]
    assert fake._store_folders["Old"] == {"Team", "Team/Used", "Team/Late", "Team/Keep"}
    assert set(fake._mails) == {"m", "late"}

    assert cleanup.restore(job_id) == 2
    assert "Team/Empty/Deep" in fake._store_folders["Old"]
    assert cleanup.restore(job_id) == 0


def test_folders_of_the_rule_tree_stay(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_store("Old")
    for path in ("team/TAB", "Root/Team/TAB", "Other", "Later"):
        fake.ensure_folder_path("Old", path)
    ws.create_folder_node("", "Team")
    ws.create_folder_node("Team", "TAB")
    cleanup = CleanupManager(ws)
    scan_id, result = _scan(ws, cleanup, "Old")
    assert _empty(result) == ["Later", "Other"]

    ws.create_folder_node("", "Later")  # added to the tree after the scan
    job_id = cleanup.start_remove(scan_id, ["Later", "Other"])
    _wait(ws, job_id)
    done = ws.year_split.get_job(job_id).public()["result"]
    assert done["removed"] == ["Other"] and "rule tree" in done["errors"][0]


def test_mailbox_and_active_pst_are_view_only(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    cleanup = CleanupManager(ws)
    for store in ("me@c.com", "Work"):  # Work receives new mail
        fake.ensure_folder_path(store, "Empty")
        scan_id, result = _scan(ws, cleanup, store)
        assert result["view_only"] and _empty(result) == []
        with pytest.raises(ValueError):
            cleanup.start_remove(scan_id, ["Empty"])


def test_nothing_is_removed_once_the_file_receives_new_mail(tmp_path: Path) -> None:
    ws, fake = _ws(tmp_path)
    fake.add_store("Old")
    fake.ensure_folder_path("Old", "Empty")
    cleanup = CleanupManager(ws)
    scan_id, _ = _scan(ws, cleanup, "Old")
    cfg = ws.storage_config
    cfg.store_policy.active_store = StoreRef(name="Old", path="")
    ws.save_storage(cfg)
    with pytest.raises(ValueError, match="New mail"):
        cleanup.start_remove(scan_id, ["Empty"])
    assert "Empty" in fake._store_folders["Old"]
