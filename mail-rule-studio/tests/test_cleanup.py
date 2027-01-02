"""Clean Up: folder sizes, and removal of empty folders only."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from test_year_split import NO_DATE, ComFolder, ComFolders, ComStore, _com, _row, _utc, _wait, _ws

from mail_rule_studio.connectors.outlook_year_split import PR_INTERNET_MESSAGE_ID
from mail_rule_studio.core.cleanup import CleanupManager, find_duplicates, summarise
from mail_rule_studio.core.models import FolderStat, MailHeader, StoreRef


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


# --- Duplicate mail ---------------------------------------------------------


def _mail(eid: str, folder: str, mid: str = "<1>", size: int = 100, **kw: str) -> MailHeader:
    fields = {"subject": "Hi", "sent_at": "2024-01-01T10:00:00", **kw}
    return MailHeader(entry_id=eid, folder_path=folder, message_id=mid, size_bytes=size, **fields)


def _pairs(mails: list[MailHeader], *kept: str) -> list[tuple[str, str]]:
    return sorted((extra.entry_id, stays.entry_id) for extra, stays in find_duplicates(mails, set(kept)))


def test_only_true_copies_count_as_duplicates() -> None:
    mails = [
        _mail("a", "A"),
        _mail("deep", "A/B"),
        _mail("other subject", "A", subject="Alarm 2"),  # a system that reuses its Message-ID
        _mail("other time", "A", sent_at="2024-01-02T10:00:00"),
        _mail("other id", "A", mid="<2>"),
        _mail("no id 1", "A", mid=""),
        _mail("no id 2", "A", mid=""),
        _mail("no date 1", "A", mid="<3>", sent_at=""),
        _mail("no date 2", "A", mid="<3>", sent_at=""),
    ]
    assert _pairs(mails) == [("a", "deep")]


def test_complete_copy_and_rule_tree_folders_stay() -> None:
    # The deeper copy lost its attachments
    assert _pairs([_mail("full", "A", size=5000), _mail("cut", "A/B", size=100)]) == [("cut", "full")]
    tree = [_mail("t1", "Team"), _mail("t2", "Team"), _mail("x", "Old/Deep")]
    assert _pairs(tree, "Team") == [("x", "t1")]
    # The only complete copy is outside the tree: nothing may be lost
    assert _pairs([_mail("t", "Team", size=100), _mail("full", "Old", size=5000)], "Team") == []


def _with_duplicates(tmp_path: Path) -> tuple[Any, Any, CleanupManager]:
    ws, fake = _ws(tmp_path)
    fake.add_store("Old")
    for eid, folder in (("keep", "P/Mail"), ("x1", "Copy"), ("x2", "Copy2"), ("bin", "Drafts"), ("single", "Copy")):
        fake.add_mail(eid, "2024-01-01T10:00:00", "2024-01-01 10:00", folder=folder, store="Old")
        fake._mails[eid].subject = "Hi"
        fake._mails[eid].headers = {"Message-ID": "<2>" if eid == "single" else "<1>"}
    return ws, fake, CleanupManager(ws)


def _run(ws: Any, job_id: str) -> dict[str, Any]:
    _wait(ws, job_id)
    job = ws.year_split.get_job(job_id).public()
    assert job["status"] == "done", job
    return job["result"]


def test_duplicates_move_to_cleanup_and_back(tmp_path: Path) -> None:
    ws, fake, cleanup = _with_duplicates(tmp_path)
    scan_id = cleanup.start_find_duplicates("Old")
    found = _run(ws, scan_id)
    assert (found["checked"], found["count"]) == (4, 2)  # Drafts are not looked at
    assert [f["path"] for f in found["folders"]] == ["Copy", "Copy2"]
    assert {e["kept_in"] for e in found["examples"]} == {"P/Mail"}

    done = _run(ws, cleanup.start_move_duplicates(scan_id, ["Copy"]))
    assert (done["moved"], done["errors"]) == (1, [])
    folders = sorted(m.folder_path for m in fake._mails.values())
    assert folders == ["Copy", "Copy2", "Drafts", "P/Mail", "_Cleanup/Copy"]
    with pytest.raises(ValueError, match="No extra copies"):
        cleanup.start_move_duplicates(scan_id, ["Copy"])
    # What was put aside is not compared again
    assert _run(ws, cleanup.start_find_duplicates("Old"))["count"] == 1

    assert ws.undo_run(done["run_id"])["restored"] == 1
    assert sorted(m.folder_path for m in fake._mails.values()) == ["Copy", "Copy", "Copy2", "Drafts", "P/Mail"]


def test_extra_copy_stays_when_the_kept_one_is_gone(tmp_path: Path) -> None:
    ws, fake, cleanup = _with_duplicates(tmp_path)
    scan_id = cleanup.start_find_duplicates("Old")
    _run(ws, scan_id)
    fake._mails["keep"].folder_path = "Deleted Items"
    done = _run(ws, cleanup.start_move_duplicates(scan_id, ["Copy", "Copy2"]))
    assert done["moved"] == 0 and len(done["errors"]) == 2 and "no longer in 'P/Mail'" in done["errors"][0]
    assert {"x1", "x2"} <= set(fake._mails)


def test_duplicates_are_not_looked_for_where_mail_arrives(tmp_path: Path) -> None:
    ws, _, cleanup = _with_duplicates(tmp_path)
    for store in ("me@c.com", "Work"):
        with pytest.raises(ValueError, match="archive PST"):
            cleanup.start_find_duplicates(store)


def test_outlook_message_ids_and_kept_copy() -> None:
    conn, _, f = _real()
    f["mail"].rows[0][PR_INTERNET_MESSAGE_ID] = "<a@b>"
    f["mail"].rows[1][PR_INTERNET_MESSAGE_ID] = "<" + "x" * 254  # cut off by Outlook
    headers, _ = conn.iter_folder_headers("Old", "Team/A%2FB", 0, 10)
    assert [h.message_id for h in headers] == ["<a@b>", ""]

    stats = {s.path: s for s in conn.list_all_folders("Old")}
    where = {"1": f["mail"], "2": f["deleted"]}
    conn2, ns = _com(ComStore("Old"))
    ns.GetItemFromID = lambda eid, _sid="": type("Item", (), {"Parent": where[eid]})()
    assert conn2.mail_is_in_folder("1", "S", stats["Team/A%2FB"])
    assert not conn2.mail_is_in_folder("2", "S", stats["Team/A%2FB"])
    assert not conn2.mail_is_in_folder("gone", "S", stats["Team/A%2FB"])
