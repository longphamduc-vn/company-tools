"""End-to-end tests for Store Lifecycle (Rotation/Failover), Rescue, Audit Undo, and FastAPI routes."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from mail_rule_studio.api.app import create_app
from mail_rule_studio.core.models import StorageLocalConfig, StorePolicy, StoreRef
from mail_rule_studio.core.store_manager import detect_year_rollover_needed, suggest_next_store


def test_store_naming_and_year_rollover(tmp_path: Path) -> None:
    policy = StorePolicy(
        base_dir=str(tmp_path),
        naming_pattern="Mail_{year}_{seq:02d}.pst",
        display_pattern="Mail_{year}_{seq:02d}",
        rotate_yearly=True,
        max_size_gb=15.0,
        active_store=StoreRef(name="Mail_2026_01", path=str(tmp_path / "Mail_2026_01.pst")),
    )
    assert detect_year_rollover_needed(StorageLocalConfig(store_policy=policy), current_year=2027) is True
    assert detect_year_rollover_needed(StorageLocalConfig(store_policy=policy), current_year=2026) is False

    name1, path1 = suggest_next_store(policy, existing_names=["Mail_2027_01"], existing_paths=[], year=2027)
    assert name1 == "Mail_2027_02"
    assert path1.endswith("Mail_2027_02.pst")


def test_fastapi_full_workflow_drag_execute_undo_rotate_rescue(tmp_path: Path) -> None:
    project_root = Path(__file__).resolve().parents[1]
    app = create_app(
        data_dir=tmp_path / "data",
        web_dir=project_root / "web",
        samples_dir=project_root / "samples",
        auth_token="secret-local-token",
        mode="demo",
    )
    client = TestClient(app)

    # 1. Static offline UI assets serve cleanly & auth token guard blocks unauthorized API calls
    assert client.get("/").status_code == 200
    assert "Mail Rule Studio" in client.get("/").text
    assert client.get("/static/styles.css").status_code == 200
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/api/state").status_code == 401
    headers = {"X-MRS-Token": "secret-local-token"}

    # 2. Initial state loads cleanly in Sandbox mode (including SCADA regex & team 1 starter rules)
    r = client.get("/api/state", headers=headers)
    assert r.status_code == 200
    state = r.json()
    assert state["status"]["connector"] == "sandbox"
    assert state["dry_run"]["folder_counts"].get("99_Alerts/SCADA") == 2
    assert state["dry_run"]["folder_counts"].get("team 1/part 1") == 3
    assert state["dry_run"]["folder_counts"].get("team 1/part 2/nguoi_4") == 1
    assert state["dry_run"]["matched_count"] > 0
    assert state["dry_run"]["unmatched_count"] > 0

    # 3. Drop an unmatched mail onto `team 1/part 2` via /api/infer + /api/tree/rule
    inf = client.post(
        "/api/infer",
        headers=headers,
        json={"mail_ids": ["sb_010", "sb_011"], "target_folder_path": "team 1/part 2"},
    )
    assert inf.status_code == 200
    opts = inf.json()["options"]
    dom_opt = next(o for o in opts if o["key"] == "common_domain")

    add_r = client.post(
        "/api/tree/rule",
        headers=headers,
        json={"folder_path": "team 1/part 2", "rules": dom_opt["rules"]},
    )
    assert add_r.status_code == 200
    assert add_r.json()["state"]["dry_run"]["matched_count"] == state["dry_run"]["matched_count"] + 2

    # 4. Upload a real .eml file and infer rules
    eml_bytes = (project_root / "samples" / "sample_mail.eml").read_bytes()
    up = client.post(
        "/api/mails/upload",
        headers=headers,
        files={"files": ("sample_mail.eml", eml_bytes, "message/rfc822")},
        data={"target_folder_path": "team 1/part 1"},
    )
    assert up.status_code == 200
    assert len(up.json()["mails"]) == 1
    assert len(up.json()["suggestions"]) >= 2

    # 5. Execute Local Rule Runner & then 1-Click Undo!
    before_mails = client.get("/api/mails", headers=headers).json()["total"]
    exec_res = client.post("/api/execute/run", headers=headers, json={})
    assert exec_res.status_code == 200
    summary = exec_res.json()["summary"]
    assert summary["total_moved"] > 0

    after_mails = client.get("/api/mails", headers=headers).json()["total"]
    assert after_mails == before_mails - summary["total_moved"]

    undo_res = client.post(f"/api/execute/undo/{summary['run_id']}", headers=headers)
    assert undo_res.status_code == 200
    assert undo_res.json()["restored"] == summary["total_moved"]

    restored_mails = client.get("/api/mails", headers=headers).json()["total"]
    assert restored_mails == before_mails

    # 6. Simulate corrupted PST -> Emergency Failover Rotation to Mail_2027_02 + auto-provision folders!
    sim = client.post(
        "/api/sandbox/simulate-error",
        headers=headers,
        json={"store_name": "Mail_2027_01", "corrupted": True},
    )
    assert sim.status_code == 200
    assert sim.json()["store"]["status"] == "error"

    rot = client.post(
        "/api/stores/rotate",
        headers=headers,
        json={
            "reason": "corrupted_failover",
            "mark_old_corrupted": True,
            "rebuild_native_rules": True,
        },
    )
    assert rot.status_code == 200
    rot_data = rot.json()
    assert rot_data["new_store"]["name"] == "Mail_2027_02"
    assert "team 1/part 1" in rot_data["provisioned_folders"]
    assert rot_data["native_sync"]["supported"] is True
    assert any(
        a["name"] == "Mail_2027_01" and a["status"] == "corrupted_replaced"
        for a in rot_data["state"]["storage_config"]["archive_stores"]
    )

    # 7. Rescue old PST folder tree & broken legacy Outlook rules
    scan = client.post(
        "/api/stores/rescue/scan-folders",
        headers=headers,
        json={"store_name": "Mail_2025_01", "apply_to_yaml": True},
    )
    assert scan.status_code == 200
    assert "02_Vendors/Automation" in scan.json()["folder_paths"]

    legacy = client.get("/api/stores/rescue/native-rules", headers=headers)
    assert legacy.status_code == 200
    broken_rules = [x for x in legacy.json()["rules"] if x["broken"]]
    assert len(broken_rules) >= 1

    imp_legacy = client.post(
        "/api/stores/rescue/import-rules",
        headers=headers,
        json={"rules": broken_rules},
    )
    assert imp_legacy.status_code == 200
    assert imp_legacy.json()["imported_rules"] >= 1

    # 8. Export branch YAML & Import Diff Preview
    exp = client.post(
        "/api/share/export",
        headers=headers,
        json={"branch_path": "team 1", "sanitize_me": True},
    )
    assert exp.status_code == 200
    assert "team 1:" in exp.json()["yaml_text"]

    prev = client.post(
        "/api/share/import/preview",
        headers=headers,
        json={"yaml_text": exp.json()["yaml_text"], "mount_under": "ImportedCopy"},
    )
    assert prev.status_code == 200
    assert prev.json()["new_folders"]


def test_move_rule_with_retroactive_migration_date_filter_and_undo(tmp_path: Path) -> None:
    from datetime import datetime, timedelta

    project_root = Path(__file__).resolve().parents[1]
    app = create_app(
        data_dir=tmp_path / "data",
        web_dir=project_root / "web",
        samples_dir=project_root / "samples",
        mode="demo",
    )
    client = TestClient(app)

    # Locate nguoi_1@company.com rule inside `team 1/part 1`
    st = client.get("/api/state").json()
    team1 = next(n for n in st["effective_doc"]["tree"] if n["name"] == "team 1")
    part1 = next(n for n in team1["children"] if n["name"] == "part 1")
    nguoi1_rule = next(r for r in part1["rules"] if (r.get("raw_shorthand") or "") == "nguoi_1@company.com")

    # 1. Dry-run preview finds 2 historical emails of nguoi_1 inside Mail_2027_01/team 1/part 1 (leaves nguoi_2 out!)
    p1 = client.post(
        "/api/tree/rule/move/preview",
        json={
            "source_path": "team 1/part 1",
            "rule_id": nguoi1_rule["id"],
            "target_path": "team 1/part 2",
            "include_inbox": False,
        },
    )
    assert p1.status_code == 200
    d1 = p1.json()
    assert d1["old_folder_match_count"] == 2
    assert d1["inbox_match_count"] == 0
    assert all(m["sender_email"] == "nguoi_1@company.com" for m in d1["sample_mails"])

    # 2. Preview with `since_date` (5 days ago) filters out the 10-day-old email -> only 1 old mail + 1 inbox mail!
    five_days_ago = (datetime.now() - timedelta(days=5)).strftime("%Y-%m-%d")
    p2 = client.post(
        "/api/tree/rule/move/preview",
        json={
            "source_path": "team 1/part 1",
            "rule_id": nguoi1_rule["id"],
            "target_path": "team 1/part 2",
            "since_date": five_days_ago,
            "include_inbox": True,
        },
    )
    assert p2.status_code == 200
    d2 = p2.json()
    assert d2["old_folder_match_count"] == 1
    assert d2["inbox_match_count"] == 1
    assert d2["total_match_count"] == 2

    # 3. Execute rule move WITH migrate_existing=True (all old mails in Active PST, without inbox)
    mv = client.post(
        "/api/tree/rule/move",
        json={
            "source_path": "team 1/part 1",
            "rule_id": nguoi1_rule["id"],
            "target_path": "team 1/part 2",
            "migrate_existing": True,
            "include_inbox": False,
        },
    )
    assert mv.status_code == 200
    mig = mv.json()["migration_summary"]
    assert mig is not None
    assert mig["total_moved"] == 2

    # Verify YAML updated: nguoi_1 is now under team 1/part 2 and removed from team 1/part 1
    new_tree = mv.json()["state"]["effective_doc"]["tree"]
    new_team1 = next(n for n in new_tree if n["name"] == "team 1")
    new_part1 = next(n for n in new_team1["children"] if n["name"] == "part 1")
    new_part2 = next(n for n in new_team1["children"] if n["name"] == "part 2")
    assert all((r.get("raw_shorthand") or "") != "nguoi_1@company.com" for r in new_part1["rules"])
    assert any((r.get("raw_shorthand") or "") == "nguoi_1@company.com" for r in new_part2["rules"])

    # Verify Sandbox Active PST state: nguoi_2's old mail stayed in part 1, while nguoi_1's 2 old mails moved to part 2!
    conn = app.state.workspace.get_connector("sandbox")
    p1_mails = conn.fetch_mails(source_store="Mail_2027_01", source_path="team 1/part 1")
    p2_mails = conn.fetch_mails(source_store="Mail_2027_01", source_path="team 1/part 2")
    assert len(p1_mails) == 1 and p1_mails[0].sender_email == "nguoi_2@company.com"
    assert sum(1 for m in p2_mails if m.sender_email == "nguoi_1@company.com") == 2

    # 4. 1-Click Undo moves nguoi_1's 2 old emails right back to Mail_2027_01/team 1/part 1!
    undo = client.post(f"/api/execute/undo/{mig['run_id']}")
    assert undo.status_code == 200
    assert undo.json()["restored"] == 2

    p1_after_undo = conn.fetch_mails(source_store="Mail_2027_01", source_path="team 1/part 1")
    assert sum(1 for m in p1_after_undo if m.sender_email == "nguoi_1@company.com") == 2


def test_fast_nested_folder_add_and_inline_rename(tmp_path: Path) -> None:
    project_root = Path(__file__).resolve().parents[1]
    app = create_app(data_dir=tmp_path / "data", web_dir=project_root / "web", mode="demo")
    client = TestClient(app)

    # Create nested path in one shot (e.g. "team 2/part 1")
    r1 = client.post("/api/tree/folder", json={"parent_path": "", "name": "team 2/part 1"})
    assert r1.status_code == 200
    assert r1.json()["folder_path"] == "team 2/part 1"

    # Rename leaf inline
    r2 = client.patch("/api/tree/folder", json={"folder_path": "team 2/part 1", "new_name": "part 1_renamed"})
    assert r2.status_code == 200
    tree = r2.json()["state"]["effective_doc"]["tree"]
    t2 = next(n for n in tree if n["name"] == "team 2")
    assert any(c["name"] == "part 1_renamed" for c in t2["children"])


def test_real_mode_starts_clean_and_isolated_from_demo(tmp_path: Path) -> None:
    from unittest.mock import patch

    project_root = Path(__file__).resolve().parents[1]
    real_dir = tmp_path / "data"
    sandbox_dir = tmp_path / "data_sandbox"

    # Prevent tests from touching any real desktop Outlook COM instance
    with patch(
        "mail_rule_studio.connectors.outlook_com.OutlookCOMConnector.get_status",
        return_value={"connector": "outlook_com", "connected": False, "mode_label": "Outlook Classic (Disconnected)", "error": "Mocked offline"},
    ):
        app = create_app(
            data_dir=real_dir,
            sandbox_data_dir=sandbox_dir,
            web_dir=project_root / "web",
            mode="real",
        )
        client = TestClient(app)

        # 1. Real mode starts 100% clean: zero demo folders, zero fake nguyenvana/Mail_2025_01 data!
        st = client.get("/api/state").json()
        assert st["mode"] == "real"
        assert st["effective_doc"]["tree"] == []
        assert st["storage_config"]["connector"] == "outlook_com"
        assert st["storage_config"]["me"] == ""
        assert st["storage_config"]["archive_stores"] == []
        assert client.get("/api/mails").status_code == 200

        # 2. Switching to Sandbox Demo uses data_sandbox/ with demo data
        sw_demo = client.post("/api/connector/switch", json={"connector": "sandbox"})
        assert sw_demo.status_code == 200
        demo_state = sw_demo.json()["state"]
        assert demo_state["mode"] == "demo"
        assert len(demo_state["effective_doc"]["tree"]) >= 3

        # 3. Switching back to Real Outlook Classic returns cleanly to data/ with ZERO demo pollution!
        sw_real = client.post("/api/connector/switch", json={"connector": "outlook_com"})
        assert sw_real.status_code == 200
        real_state = sw_real.json()["state"]
        assert real_state["mode"] == "real"
        assert real_state["effective_doc"]["tree"] == []

        # 4. Adding a real folder and then calling /api/workspace/clear wipes cleanly
        client.post("/api/tree/folder", json={"parent_path": "", "name": "RealTeam/PartA"})
        assert len(client.get("/api/state").json()["effective_doc"]["tree"]) == 1
        clr = client.post("/api/workspace/clear")
        assert clr.status_code == 200
        assert clr.json()["state"]["effective_doc"]["tree"] == []


def test_outlook_default_store_priority_getrules_only_default_and_fallback(tmp_path: Path) -> None:
    """Verify Default Store is prioritized first, GetRules() only probed on Default Store,
    missing source store falls back to Default Inbox, and stale storage.local.yaml self-heals."""
    from mail_rule_studio.connectors.outlook_com import OutlookCOMConnector
    from mail_rule_studio.core.yaml_store import load_storage_config, save_storage_config
    from mail_rule_studio.core.models import SourceFolderConfig

    class _FakeCol:
        def __init__(self, name: str) -> None:
            self.Name = name

    class _FakeCols:
        def __init__(self, names: list[str]) -> None:
            self._names = list(names)

        @property
        def Count(self) -> int:
            return len(self._names)

        def Item(self, idx: int) -> _FakeCol:
            return _FakeCol(self._names[idx - 1])

        def Add(self, name: str) -> None:
            self._names.append(name)

    class _FakeTable:
        def __init__(self, rows: list[tuple]) -> None:
            self.Columns = _FakeCols(["EntryID", "Subject", "MessageClass"])
            self._rows = rows

        def Sort(self, *_args: object) -> None:
            return None

        def GetArray(self, limit: int) -> list[tuple]:
            return self._rows[:limit]

    class _FakeFolder:
        def __init__(self, name: str, store: object, rows: list[tuple] | None = None) -> None:
            self.Name = name
            self.Store = store
            self.Folders = _FakeCollection([])
            self._rows = rows or []

        def GetTable(self) -> _FakeTable:
            return _FakeTable(self._rows)

    class _FakeCollection:
        def __init__(self, items: list) -> None:
            self._items = items

        @property
        def Count(self) -> int:
            return len(self._items)

        def Item(self, idx: int):
            return self._items[idx - 1]

        def __iter__(self):
            return iter(self._items)

    class _FakeStore:
        def __init__(self, name: str, sid: str, fp: str, has_inbox: bool = True) -> None:
            self.DisplayName = name
            self.StoreID = sid
            self.FilePath = fp
            self.ExchangeStoreType = 0
            self.get_rules_calls = 0
            self._root = _FakeFolder(name, self)
            self._inbox = (
                _FakeFolder(
                    "Inbox",
                    self,
                    rows=[
                        (
                            "eid_real_1",
                            "Real Corporate Mail",
                            "IPM.Note",
                            "Colleague",
                            "2027-01-01 10:00",
                            True,
                            "",
                            "phamduclong04@lgdisplay.com",
                            "",
                            "colleague@lgdisplay.com",
                            "colleague@lgdisplay.com",
                            False,
                        )
                    ],
                )
                if has_inbox
                else None
            )

        def GetRootFolder(self) -> _FakeFolder:
            return self._root

        def GetDefaultFolder(self, _code: int) -> _FakeFolder:
            if self._inbox is None:
                raise RuntimeError("No inbox in archive PST")
            return self._inbox

        def GetRules(self):
            self.get_rules_calls += 1
            return _FakeCollection([])

    pst_archive = _FakeStore("Archive 2026", "sid_arch", r"D:\outlook\Archive_2026.pst", has_inbox=False)
    pst_draft = _FakeStore("Draft", "sid_draft", r"D:\outlook\draft.pst", has_inbox=True)
    default_ost = _FakeStore("phamduclong04@lgdisplay.com", "sid_default", r"C:\Users\Admin\phamduclong04.ost", has_inbox=True)
    pst_store = _FakeStore("Store_2026", "sid_store", r"D:\OutlookArchives\Store_2026.pst", has_inbox=False)

    class _FakeNS:
        def __init__(self) -> None:
            # Default store is intentionally NOT first (mirrors real Outlook Data Files order!)
            self.Stores = _FakeCollection([pst_archive, pst_draft, default_ost, pst_store])
            self.DefaultStore = default_ost
            self.Accounts = _FakeCollection([type("Acc", (), {"SmtpAddress": "phamduclong04@lgdisplay.com"})()])

        def GetDefaultFolder(self, _code: int) -> _FakeFolder:
            return default_ost._inbox  # type: ignore[return-value]

    fake_ns = _FakeNS()
    fake_app = type("FakeApp", (), {"Version": "16.0"})()

    conn = OutlookCOMConnector()
    # Bypass Windows COM thread by executing submitted callbacks directly against fake_app/fake_ns
    conn._worker.submit = lambda fn, timeout=30.0: fn(fake_app, fake_ns)  # type: ignore[method-assign]

    # 1. list_stores() puts Default Store first & ONLY probes GetRules() on Default Store!
    stores = conn.list_stores()
    assert stores[0].name == "phamduclong04@lgdisplay.com"
    assert stores[0].is_default is True
    assert default_ost.get_rules_calls == 1
    assert pst_archive.get_rules_calls == 0
    assert pst_draft.get_rules_calls == 0
    assert pst_store.get_rules_calls == 0

    # 2. list_source_folders() puts Default Store Inbox FIRST!
    sources = conn.list_source_folders()
    assert sources[0]["store"] == "phamduclong04@lgdisplay.com"
    assert "(Default)" in sources[0]["label"]

    # 3. fetch_mails() with non-existent stale store falls back cleanly to Default Inbox!
    mails = conn.fetch_mails(source_store="nguyenvana@company.com (IMAP)", source_path="Inbox")
    assert len(mails) == 1
    assert mails[0].subject == "Real Corporate Mail"
    assert mails[0].sender_email == "colleague@lgdisplay.com"
    assert mails[0].store_name == "phamduclong04@lgdisplay.com"

    # 4. Self-healing stale storage.local.yaml in WorkspaceManager via /api/state
    project_root = Path(__file__).resolve().parents[1]
    real_dir = tmp_path / "real_data"
    real_dir.mkdir(parents=True, exist_ok=True)
    stale_cfg = StorageLocalConfig(
        connector="outlook_com",
        me="nguyenvana@company.com",
        source_folders=[SourceFolderConfig(store="nguyenvana@company.com (IMAP)", path="Inbox")],
        store_policy=StorePolicy(active_store=StoreRef(name="Mail_2027_01", path=r"D:\fake\Mail_2027_01.pst")),
    )
    save_storage_config(real_dir / "storage.local.yaml", stale_cfg)

    app = create_app(data_dir=real_dir, web_dir=project_root / "web", mode="real")
    app.state.workspace._outlook = conn
    client = TestClient(app)

    r = client.get("/api/state")
    assert r.status_code == 200
    body = r.json()
    assert len(body["mails"]) == 1
    assert body["storage_config"]["source_folders"][0]["store"] == "phamduclong04@lgdisplay.com"
    assert body["storage_config"]["me"] == "phamduclong04@lgdisplay.com"
    assert body["storage_config"]["store_policy"]["active_store"]["name"] in ("Archive 2026", "Draft", "Store_2026")
    assert body["file_paths"]["personal_rules_yaml"].endswith("personal-rules.yaml")
    assert body["file_paths"]["source_file_path"] == r"C:\Users\Admin\phamduclong04.ost"
    assert body["file_paths"]["active_store_file_path"].endswith(".pst")

    healed = load_storage_config(real_dir / "storage.local.yaml")
    assert healed.source_folders[0].store == "phamduclong04@lgdisplay.com"


def test_default_pst_dir_prefers_drive_d_and_settings_policy_update(tmp_path: Path) -> None:
    import os
    from mail_rule_studio.core.store_manager import default_pst_base_dir

    if os.name == "nt" and os.path.exists("D:\\"):
        assert default_pst_base_dir().upper().startswith("D:\\")

    project_root = Path(__file__).resolve().parents[1]
    app = create_app(data_dir=tmp_path / "data", web_dir=project_root / "web", mode="demo")
    client = TestClient(app)

    res = client.put(
        "/api/stores/policy",
        json={
            "base_dir": r"D:\outlook",
            "max_size_gb": 20.0,
            "warn_ratio": 0.8,
            "inbox_limit": 200,
            "root_subfolder": "ArchiveRoot",
            "rotate_yearly": True,
        },
    )
    assert res.status_code == 200
    cfg = res.json()["state"]["storage_config"]
    assert cfg["store_policy"]["base_dir"] == r"D:\outlook"
    assert cfg["store_policy"]["max_size_gb"] == 20.0
    assert cfg["store_policy"]["warn_ratio"] == 0.8
    assert cfg["inbox_limit"] == 200
    assert cfg["store_policy"]["active_store"]["root_subfolder"] == "ArchiveRoot"


def test_mail_detail_viewer_and_auto_attach_pst(tmp_path: Path) -> None:
    project_root = Path(__file__).resolve().parents[1]
    pst_dir = tmp_path / "pst_dir"
    pst_dir.mkdir()
    unmounted_pst = pst_dir / "Archive_Old_2024.pst"
    unmounted_pst.write_bytes(b"pst-dummy-bytes")

    app = create_app(data_dir=tmp_path / "data", web_dir=project_root / "web", mode="demo")
    client = TestClient(app)

    # 1. Click email -> POST /api/mails/detail returns full body, HTML, recipients, attachments
    det = client.post("/api/mails/detail", json={"entry_id": "sb_001", "store_id": "store_imap_main"})
    assert det.status_code == 200
    d = det.json()
    assert d["subject"].startswith("[Part 1]")
    assert d["sender_email"] == "nguoi_1@company.com"
    assert d["body_text"]
    assert d["body_html"]
    assert len(d["attachments"]) == 2
    assert d["attachments"][0]["name"] == "Part1_Rev3.pdf"

    # Open in client endpoint succeeds
    op = client.post("/api/mails/open", json={"entry_id": "sb_001", "store_id": "store_imap_main"})
    assert op.status_code == 200 and op.json()["ok"] is True

    # 2. Point base_dir to tmp pst_dir -> disk_psts discovers unmounted Archive_Old_2024.pst
    client.put("/api/stores/policy", json={"base_dir": str(pst_dir)})
    st_info = client.get("/api/stores").json()
    disk_item = next(x for x in st_info["disk_psts"] if x["filename"] == "Archive_Old_2024.pst")
    assert disk_item["mounted"] is False

    # 3. 1-Click Attach into Outlook mounts it, sets active, and provisions YAML folders
    att = client.post(
        "/api/stores/attach",
        json={
            "file_path": str(unmounted_pst),
            "display_name": "Archive_Old_2024",
            "set_active": True,
            "provision_folders": True,
        },
    )
    assert att.status_code == 200
    assert att.json()["store"]["name"] == "Archive_Old_2024"
    assert "team 1/part 1" in att.json()["provisioned_folders"]

    st_info2 = client.get("/api/stores").json()
    disk_item2 = next(x for x in st_info2["disk_psts"] if x["filename"] == "Archive_Old_2024.pst")
    assert disk_item2["mounted"] is True

    # 4. Setting an unmounted .pst path via PUT /api/stores/policy attaches an existing file, never creates one
    new_pst = pst_dir / "Auto_2027_03.pst"
    policy = {
        "auto_attach_pst": True,
        "active_store_name": "Auto_2027_03",
        "active_store_path": str(new_pst),
    }
    res = client.put("/api/stores/policy", json=policy)
    assert res.status_code == 200
    assert res.json()["auto_attached"] is None
    assert str(new_pst) in res.json()["auto_attach_error"]

    new_pst.write_bytes(b"pst-dummy-bytes")
    res = client.put("/api/stores/policy", json=policy)
    assert res.json()["auto_attach_error"] is None
    assert res.json()["auto_attached"]["name"] == "Auto_2027_03"


def test_outlook_move_before_save_and_copy_without_draft() -> None:
    """Verify Move calls Move() before Save() and Copy uses SaveAs(olMSGUnicode)+OpenSharedItem (never Item.Copy())."""
    from mail_rule_studio.connectors.outlook_com import OL_MSG_UNICODE, OutlookCOMConnector
    from mail_rule_studio.core.models import ActionConfig, MailMessage

    events: list[str] = []

    class _FakeMail:
        def __init__(self, eid: str) -> None:
            self.EntryID = eid
            self.UnRead = True
            self.FlagStatus = 0
            self.Categories = ""

        def Save(self) -> None:
            events.append(f"save:{self.EntryID}")

        def Copy(self) -> "_FakeMail":
            events.append("BAD_ITEM_COPY")
            return _FakeMail("bad_draft_copy")

        def SaveAs(self, path: str, fmt: int) -> None:
            assert fmt == OL_MSG_UNICODE
            events.append("save_as_msg_unicode")
            Path(path).write_bytes(b"msg-bytes")

        def Close(self, _mode: int) -> None:
            events.append(f"close:{self.EntryID}")

        def Move(self, _folder: object) -> "_FakeMail":
            events.append(f"move:{self.EntryID}")
            return _FakeMail(f"moved_{self.EntryID}")

    class _FakeFolder:
        def __init__(self, name: str) -> None:
            self.Name = name
            self.Folders = _FakeFolderList()

    class _FakeFolderList:
        def __init__(self) -> None:
            self._items: list[_FakeFolder] = []

        def Add(self, name: str) -> _FakeFolder:
            f = _FakeFolder(name)
            self._items.append(f)
            return f

        def __iter__(self):
            return iter(self._items)

    class _FakeStore:
        def __init__(self) -> None:
            self.DisplayName = "store-2026"
            self.StoreID = "sid_pst"
            self.FilePath = r"D:\outlook\store-2026.pst"
            self._root = _FakeFolder("store-2026")

        def GetRootFolder(self) -> _FakeFolder:
            return self._root

    pst = _FakeStore()

    class _FakeNS:
        def __init__(self) -> None:
            self.Stores = [pst]

        def GetItemFromID(self, eid: str, _sid: str = "") -> _FakeMail:
            return _FakeMail(eid)

        def OpenSharedItem(self, path: str) -> _FakeMail:
            assert Path(path).exists()
            events.append("open_shared_item")
            return _FakeMail("shared_clean_item")

    conn = OutlookCOMConnector()
    fake_ns = _FakeNS()
    conn._worker.submit = lambda fn, timeout=30.0: fn(object(), fake_ns)  # type: ignore[method-assign]

    mail = MailMessage(entry_id="orig_1", store_id="sid_imap", subject="Test")

    # 1. Normal Move + Flag: Move MUST happen BEFORE Save()!
    events.clear()
    new_eid, new_sid, _ = conn.move_mail(
        mail,
        target_store_name="store-2026",
        target_folder_path="Team2/TAB",
        actions=ActionConfig(move_to_folder=True, copy_instead=False, flag=True),
    )
    assert new_eid == "moved_orig_1"
    assert new_sid == "sid_pst"
    assert events == ["move:orig_1", "save:moved_orig_1"]

    # 2. Copy Only + Flag: MUST use SaveAs(olMSGUnicode) + OpenSharedItem + Move (NEVER Item.Copy()!)
    events.clear()
    c_eid, c_sid, _ = conn.move_mail(
        mail,
        target_store_name="store-2026",
        target_folder_path="Team2/TAB",
        actions=ActionConfig(move_to_folder=True, copy_instead=True, flag=True),
    )
    assert c_eid == "moved_shared_clean_item"
    assert c_sid == "sid_pst"
    assert "BAD_ITEM_COPY" not in events
    assert events[:3] == ["save_as_msg_unicode", "open_shared_item", "move:shared_clean_item"]
    assert "save:moved_shared_clean_item" in events







