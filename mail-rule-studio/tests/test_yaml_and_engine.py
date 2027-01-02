"""Unit tests for Tree-as-Rule YAML, 2-layer merge, matcher, inference, and conflict detector."""

from __future__ import annotations

from pathlib import Path

from mail_rule_studio.core.conflict_detector import (
    analyze_native_compatibility,
    compile_native_rules_plan,
    detect_conflicts,
)
from mail_rule_studio.core.inference import suggest_rules_for_mails
from mail_rule_studio.core.models import MailMessage
from mail_rule_studio.core.rule_engine import match_mail, run_dry_run
from mail_rule_studio.core.yaml_store import (
    apply_import_yaml,
    build_effective_document,
    dump_rules_yaml,
    export_branch_yaml,
    find_node,
    move_folder,
    move_rule_between_folders,
    parse_rules_yaml,
    preview_import_yaml,
)


def _mail(eid: str, sender: str, subject: str = "Test", attachments: list[str] | None = None, to: list[str] | None = None) -> MailMessage:
    return MailMessage(
        entry_id=eid,
        sender_email=sender,
        sender_name=sender.split("@")[0],
        subject=subject,
        to=to or ["me@company.com"],
        has_attachment=bool(attachments),
        attachments=attachments or [],
    )


def test_tree_as_rule_shorthand_roundtrip_and_matching() -> None:
    raw = """
team 1:
  part 1:
    _rule:
      - nguoi_1@company.com
      - nguoi_2@company.com
      - nguoi_ten_ngan
  part 2:
    _rule:
      - nguoi_3@company.com
    nguoi_4:
      _rule:
        - nguoi_4@company.com
"""
    doc = parse_rules_yaml(raw)
    assert find_node(doc.tree, "team 1/part 1") is not None
    assert len(find_node(doc.tree, "team 1/part 1").rules) == 3  # type: ignore[union-attr]

    # Round-trip keeps shorthand strings clean
    dumped = dump_rules_yaml(doc)
    assert "- nguoi_1@company.com" in dumped
    assert "- nguoi_2@company.com" in dumped
    assert "team 1:" in dumped

    # Match nguoi_1 -> team 1/part 1
    hits1 = match_mail(doc, _mail("1", "nguoi_1@company.com"))
    assert hits1 and hits1[0].target_folder_path == "team 1/part 1"

    # Match bare substring nguoi_ten_ngan -> team 1/part 1
    hits_short = match_mail(doc, _mail("1b", "nguoi_ten_ngan.dept@company.com"))
    assert hits_short and hits_short[0].target_folder_path == "team 1/part 1"

    # Match nguoi_4 -> deeper subfolder team 1/part 2/nguoi_4
    hits4 = match_mail(doc, _mail("4", "nguoi_4@company.com"))
    assert hits4 and hits4[0].target_folder_path == "team 1/part 2/nguoi_4"


def test_deepest_first_priority_and_inherit_parent() -> None:
    raw = """
schema_version: 1
tree:
  00_VIP:
    _priority: 1
    _rule:
      - boss@company.com
  team 1:
    part 1:
      _rule:
        - subject: "[Part 1]"
      nguoi_1:
        _inherit_parent: true
        _rule:
          - nguoi_1@company.com
"""
    doc = parse_rules_yaml(raw)

    # Child with _inherit_parent=True matches ONLY when parent [Part 1] ALSO matches
    m_with_tag = _mail("1", "nguoi_1@company.com", subject="[Part 1] Ban ve")
    m_without_tag = _mail("2", "nguoi_1@company.com", subject="An trua khong?")

    h_with = match_mail(doc, m_with_tag)
    assert h_with[0].target_folder_path == "team 1/part 1/nguoi_1"

    h_without = match_mail(doc, m_without_tag)
    assert h_without == []

    # Explicit _priority: 1 beats deeper folders
    m_boss = _mail("3", "boss@company.com", subject="[Part 1] Khan cap")
    h_boss = match_mail(doc, m_boss)
    assert h_boss[0].target_folder_path == "00_VIP"


def test_complex_rule_variables_except_regex_and_attachments() -> None:
    raw = """
schema_version: 1
variables:
  vendors: ["@siemens.com", "@rockwell.com"]
tree:
  team 1:
    part 1:
      _rule:
        - label: "Vendor Quote"
          all:
            - from_domain: "$vendors"
            - regex: "\\\\[Part\\\\s*1\\\\]"
            - attachment_ext: [".pdf", ".xlsx"]
          except:
            - subject: "[Draft]"
"""
    doc = parse_rules_yaml(raw)
    ok_mail = _mail("1", "sales@siemens.com", "[Part 1] Bao gia", attachments=["Quote.pdf"])
    draft_mail = _mail("2", "sales@siemens.com", "[Part 1] [Draft] Bao gia", attachments=["Quote.pdf"])
    no_att_mail = _mail("3", "sales@siemens.com", "[Part 1] Bao gia", attachments=[])

    assert len(match_mail(doc, ok_mail)) == 1
    assert len(match_mail(doc, draft_mail)) == 0
    assert len(match_mail(doc, no_att_mail)) == 0

    compat = analyze_native_compatibility(doc)
    assert len(compat) == 1 and compat[0].compatible is False


def test_two_layer_merge_with_overrides(tmp_path: Path) -> None:
    team_file = tmp_path / "team1.yaml"
    team_file.write_text(
        """
schema_version: 1
tree:
  team 1:
    part 1:
      _rule:
        - nguoi_1@company.com
        - nguoi_2@company.com
    part 2:
      _rule:
        - nguoi_3@company.com
""",
        encoding="utf-8",
    )
    personal_yaml = f"""
schema_version: 1
team_sources:
  - name: "Team 1"
    path: "{team_file.as_posix()}"
    enabled: true
overrides:
  "team 1/part 1":
    remove_rules:
      - nguoi_2@company.com
    add_rules:
      - khach_rieng@client.com
  "team 1/part 2":
    remap_folder: "MyWork/Part2"
tree:
  00_Personal:
    _rule:
      - private@home.com
"""
    personal_doc = parse_rules_yaml(personal_yaml)
    effective, warnings = build_effective_document(personal_doc, base_dir=tmp_path)
    assert warnings == []

    # nguoi_2 was removed via override; khach_rieng was added
    assert match_mail(effective, _mail("1", "nguoi_1@company.com"))[0].target_folder_path == "team 1/part 1"
    assert match_mail(effective, _mail("2", "nguoi_2@company.com")) == []
    assert match_mail(effective, _mail("3", "khach_rieng@client.com"))[0].target_folder_path == "team 1/part 1"

    # part 2 remapped to MyWork/Part2
    assert match_mail(effective, _mail("4", "nguoi_3@company.com"))[0].target_folder_path == "MyWork/Part2"
    # personal branch merged
    assert match_mail(effective, _mail("5", "private@home.com"))[0].target_folder_path == "00_Personal"


def test_branch_export_sanitize_and_import_diff() -> None:
    doc = parse_rules_yaml(
        """
schema_version: 1
variables:
  vendors: ["@siemens.com"]
  unused_var: ["@unused.com"]
tree:
  team 1:
    part 1:
      _rule:
        - nguoi_1@company.com
        - label: "Gửi tới tôi"
          to_cc: "nguyenvana@company.com"
        - "$vendors"
  team 2:
    part 9:
      _rule:
        - other@company.com
"""
    )
    exported_yaml, sanitized = export_branch_yaml(
        doc,
        branch_path="team 1",
        sanitize_me=True,
        me_email="nguyenvana@company.com",
    )
    assert sanitized == 1
    assert "{{ME}}" in exported_yaml
    assert "nguyenvana@company.com" not in exported_yaml
    assert "vendors:" in exported_yaml
    assert "unused_var:" not in exported_yaml
    assert "team 2:" not in exported_yaml

    # Import into a colleague's workspace that already has nguoi_1 in a different folder -> detects conflict!
    colleague = parse_rules_yaml(
        """
schema_version: 1
tree:
  old_folder:
    _rule:
      - nguoi_1@company.com
"""
    )
    diff = preview_import_yaml(colleague, exported_yaml)
    assert diff.conflict_count == 1
    assert "team 1/part 1" in diff.new_folders

    merged, _ = apply_import_yaml(colleague, exported_yaml, strategy="skip_conflicts")
    part1 = find_node(merged.tree, "team 1/part 1")
    assert part1 is not None
    # nguoi_1 skipped because of conflict, other 2 rules added
    assert len(part1.rules) == 2


def test_tree_mutations_and_conflict_detector() -> None:
    doc = parse_rules_yaml(
        """
tree:
  team 1:
    part 1:
      _rule:
        - nguoi_1@company.com
    part 2:
      _rule:
        - nguoi_1@company.com
        - "@gmail.com"
"""
    )
    conflicts = detect_conflicts(doc)
    kinds = {c.kind for c in conflicts}
    assert "duplicate_rule" in kinds
    assert "broad_rule" in kinds

    # Move rule from part 1 to part 2 and move folder part 2 to root
    p1 = find_node(doc.tree, "team 1/part 1")
    assert p1 is not None
    move_rule_between_folders(doc.tree, "team 1/part 1", p1.rules[0].id, "team 1/part 2")
    assert len(p1.rules) == 0
    move_folder(doc.tree, "team 1/part 2", "")
    assert find_node(doc.tree, "part 2") is not None


def test_smart_inference_single_and_multi_mail() -> None:
    corpus = [
        _mail("1", "lan@omron.vn", "[Part 2] Bao gia 1"),
        _mail("2", "billing@omron.vn", "[Part 2] Hoa don 2"),
        _mail("3", "user@gmail.com", "Random"),
    ]
    # Single mail offers exact sender, domain, subject tag, combo, subfolder
    opts1 = suggest_rules_for_mails([corpus[0]], corpus, "team 1/part 2", me_email="me@company.com")
    keys1 = {o.key for o in opts1}
    assert "exact_sender" in keys1
    assert "sender_domain" in keys1
    assert "subject_tag" in keys1
    assert "create_subfolder_sender" in keys1

    # Public domain gets a warning
    opts_gmail = suggest_rules_for_mails([corpus[2]], corpus, "team 1/part 2")
    dom_opt = next(o for o in opts_gmail if o.key == "sender_domain")
    assert dom_opt.warning is not None

    # Multiple mails from same domain + same [Part 2] tag
    opts_multi = suggest_rules_for_mails([corpus[0], corpus[1]], corpus, "team 1/part 2")
    keys_multi = {o.key for o in opts_multi}
    assert "distinct_senders" in keys_multi
    assert "common_domain" in keys_multi
    assert "common_subject_tag" in keys_multi

    # Dry-run report counts
    doc = parse_rules_yaml("tree:\n  team 1:\n    part 2:\n      _rule: ['@omron.vn']\n")
    dr = run_dry_run(doc, corpus, active_store_name="Mail_2027_01")
    assert dr.matched_count == 2
    assert dr.unmatched_count == 1


def test_native_rule_consolidation_merges_same_folder_senders() -> None:
    doc = parse_rules_yaml(
        """
schema_version: 1
tree:
  team 1:
    part 1:
      _rule:
        - nguoi_1@company.com
        - nguoi_2@company.com
        - "@partner.com"
        - label: "Regex runner only"
          regex: "\\\\[ALARM\\\\]"
    part 2:
      _rule:
        - nguoi_3@company.com
        - subject: "[Part 2]"
        - label: "Combo"
          from: "vip@vendor.com"
          subject: "[Quote]"
"""
    )
    plan = compile_native_rules_plan(doc)

    # team 1/part 1: full senders merge into 1 rule; a domain uses another Outlook condition, so it gets its own rule
    p1_info = plan["per_folder"]["team 1/part 1"]
    assert p1_info["native_rule_count"] == 2
    assert p1_info["consolidated_conditions"] == 3
    assert p1_info["runner_only_count"] == 1

    p1_compiled = [c for c in plan["compiled_rules"] if c["folder_path"] == "team 1/part 1"]
    assert [(c["rule_name"], c["senders"]) for c in p1_compiled] == [
        ("[MRS:team 1/part 1] Senders", ["nguoi_1@company.com", "nguoi_2@company.com"]),
        ("[MRS:team 1/part 1] Domains", ["@partner.com"]),
    ]

    # team 1/part 2: 1 sender rule + 1 subject rule + 1 combined AND rule = 3 Native Rules
    p2_info = plan["per_folder"]["team 1/part 2"]
    assert p2_info["native_rule_count"] == 3
    assert p2_info["consolidated_conditions"] == 3

