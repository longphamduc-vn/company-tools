"""Split by Year with the folders of the rule tree instead of the old folders."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from test_year_split import ComStore, _com, _wait, _ws

from mail_rule_studio.core.models import MailHeader, StoreHealthInfo, StoreRef

OLD = "mails/sw technology/process/db"
YAML = """schema_version: 1
tree:
  1. PO Module:
    5. DB:
      _rule:
      - hoang@lgd.com
      - subject: Wafer
    Reports:
      _rule:
      - body: secret
"""


def _setup(tmp_path: Path, root: str = "") -> tuple[Any, Any]:
    ws, fake = _ws(tmp_path)
    cfg = ws.storage_config
    cfg.store_policy.active_store = StoreRef(name="Work", path="D:\\none\\Work.pst", root_subfolder=root)
    ws.save_storage(cfg)
    ws.save_raw_personal_yaml(YAML)
    fake.add_store("Old")
    fake.add_store("Mail_2024_01")
    for eid, sender in (("rule", "Hoang@LGD.com"), ("other", "someone@x.com"), ("internal", "/o=lgd/cn=hoang")):
        fake.add_mail(eid, "2024-01-01T10:00:00", "2024-01-01 10:00", folder=OLD, store="Old")
        fake._mails[eid].sender_email = sender
    fake.add_mail("body", "2024-01-02T10:00:00", "2024-01-02 10:00", folder=OLD, store="Old")
    fake._mails["body"].sender_email = "x@y.com"

    def details(mails: list[Any]) -> dict[str, Any]:
        out = {m.entry_id: fake._mails[m.entry_id].model_copy(deep=True) for m in mails}
        for eid, mail in out.items():
            if eid == "internal":
                mail.sender_email = "hoang@lgd.com"
            if eid == "body":
                mail.body_text = "a secret"
        return out

    fake.load_mail_details = details
    return ws, fake


def _job(ws: Any, job_id: str) -> dict[str, Any]:
    job = _wait(ws, job_id)
    assert job["status"] == "done", job
    return job["result"]


def _where(fake: Any) -> dict[str, tuple[str, str]]:
    return {m.subject: (m.store_name, m.folder_path) for m in fake._mails.values()}


def test_mail_goes_to_its_rule_folder_in_the_year_file(tmp_path: Path) -> None:
    ws, fake = _setup(tmp_path)
    scan = ws.year_split.start_scan("Old")
    _job(ws, scan)
    arrange = ws.year_split.start_arrange(scan)
    found = _job(ws, arrange)
    db, reports = "1. PO Module/5. DB", "1. PO Module/Reports"
    assert found["years"]["2024"] == {"matched": 3, "misplaced": 3, "folders": {db: 2, reports: 1}}
    assert found["undecided"] == 0
    done = _job(ws, ws.year_split.start_move(scan, {"2024": "Mail_2024_01"}, arrange))
    assert (done["moved"], done["errors"]) == (4, [])
    assert _where(fake) == {
        "rule": ("Mail_2024_01", db),
        "internal": ("Mail_2024_01", db),
        "body": ("Mail_2024_01", reports),
        "other": ("Mail_2024_01", OLD),
    }
    assert ws.undo_run(done["run_id"])["restored"] == 4
    assert set(_where(fake).values()) == {("Old", OLD)}


def test_mail_already_split_is_sorted_within_its_file(tmp_path: Path) -> None:
    ws, fake = _setup(tmp_path, root="Team")
    scan = ws.year_split.start_scan("Old")
    _job(ws, scan)
    arrange = ws.year_split.start_arrange(scan)
    _job(ws, arrange)
    done = _job(ws, ws.year_split.start_move(scan, {"2024": "Old"}, arrange))
    assert (done["moved"], done["skipped"], done["remaining"]) == (3, 1, 0)
    assert _where(fake)["rule"] == ("Old", "Team/1. PO Module/5. DB") and _where(fake)["other"] == ("Old", OLD)
    # Nothing is left to sort the second time
    scan = ws.year_split.start_scan("Old")
    _job(ws, scan)
    arrange = ws.year_split.start_arrange(scan)
    assert _job(ws, arrange)["years"]["2024"]["misplaced"] == 0


def test_rule_folders_must_belong_to_the_scan(tmp_path: Path) -> None:
    ws, _ = _setup(tmp_path)
    first = ws.year_split.start_scan("Old")
    _job(ws, first)
    arrange = ws.year_split.start_arrange(first)
    _job(ws, arrange)
    second = ws.year_split.start_scan("Old")
    _job(ws, second)
    with pytest.raises(ValueError, match="do not belong"):
        ws.year_split.start_move(second, {"2024": "Mail_2024_01"}, arrange)


def test_source_is_found_by_file_when_names_are_the_same(tmp_path: Path) -> None:
    ws, fake = _setup(tmp_path)
    same = {"Outlook Data File": "D:\\a\\Mail_2023_01.pst", "outlook data file": "D:\\a\\Mail_2024_01.pst"}
    for key, path in same.items():
        fake.add_store(key, path=path)
    asked: list[str] = []
    fake.list_mail_folders = lambda store: asked.append(store) or []
    result = _job(ws, ws.year_split.start_scan("d:\\a\\mail_2024_01.pst"))
    assert result["store_ref"] == "D:\\a\\Mail_2024_01.pst"
    assert ws.year_split.list_folders("d:\\a\\mail_2024_01.pst") == []
    assert asked == ["D:\\a\\Mail_2024_01.pst"] * 2


class NamedStore:
    """A PST as Outlook shows it; `denied` lists the ways of naming it that Outlook refuses."""

    StoreID = "id"

    def __init__(self, path: str, denied: tuple[str, ...]) -> None:
        self.FilePath, self.shown, self.denied = path, "Outlook Data File", denied
        self.PropertyAccessor = self

    DisplayName = property(lambda self: self.shown)
    Name = property(lambda self: self.shown, lambda self, value: self._rename("root", value))

    def GetRootFolder(self) -> "NamedStore":
        return self

    def SetProperty(self, _tag: str, value: str) -> None:
        self._rename("property", value)

    def _rename(self, way: str, value: str) -> None:
        if way in self.denied:
            raise PermissionError(f"{way} denied")
        self.shown = value


@pytest.mark.parametrize("denied", [("property",), ("root",), ("property", "root")])
def test_year_files_are_named_in_outlook(tmp_path: Path, denied: tuple[str, ...]) -> None:
    ws, _ = _ws(tmp_path)
    year, other = NamedStore(str(tmp_path / "Mail_2024_01.pst"), denied), NamedStore("D:\\mine\\Own.pst", ())
    conn, ns = _com(ComStore("me"))
    ns.Stores = [year, other]
    ws._outlook = conn
    stores = [StoreHealthInfo(name=s.DisplayName, file_path=s.FilePath, store_type="pst") for s in (year, other)]
    works = len(denied) == 1
    assert ws._name_year_psts(stores) is works
    assert year.shown == ("Mail_2024_01" if works else "Outlook Data File") and other.shown == "Outlook Data File"
    assert ("denied" in conn.store_name_problem) is not works
    assert ws._name_year_psts(stores) is False  # refused once: not asked again at every refresh


def test_sorting_many_mails_is_quick(tmp_path: Path) -> None:
    ws, _ = _setup(tmp_path)
    ws.save_raw_personal_yaml(
        "schema_version: 1\ntree:\n" + "".join(f"  F{i}:\n    _rule:\n    - a{i}@x.com\n    - b{i}@x.com\n" for i in range(60))
    )
    scan = ws.year_split.start_scan("Old")
    _job(ws, scan)
    ws.year_split.get_job(scan).headers = [
        MailHeader(entry_id=str(i), sender_email=f"b{i % 90}@x.com", sent_at="2024-01-01T10:00:00") for i in range(5000)
    ]
    started = time.monotonic()
    _job(ws, ws.year_split.start_arrange(scan))
    took = time.monotonic() - started
    print("5000 mails:", round(took, 2), "s")
    assert took < 5
