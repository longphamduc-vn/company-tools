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



