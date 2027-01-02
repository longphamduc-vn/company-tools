"""Tree-as-Rule YAML parser, serializer, 2-layer merger, branch exporter, and diff importer."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Optional

import yaml

from .models import (
    ActionConfig,
    BranchDiffItem,
    BranchOverride,
    ConditionAtom,
    ImportDiffReport,
    RuleEntry,
    RulesDocument,
    StorageLocalConfig,
    TeamSource,
    TreeMetadata,
    TreeNode,
)

RESERVED_KEYS = {"_rule", "_rules", "_actions", "_enabled", "_priority", "_inherit_parent", "_remap_folder"}

SHORTHAND_FIELD_OPS: dict[str, tuple[str, str]] = {
    "from": ("from", "equals"),
    "from_domain": ("from_domain", "equals"),
    "to": ("to", "contains"),
    "cc": ("cc", "contains"),
    "to_cc": ("to_cc", "contains"),
    "subject": ("subject", "contains"),
    "subject_regex": ("subject", "regex"),
    "regex": ("subject", "regex"),
    "body": ("body", "contains"),
    "has_attachment": ("has_attachment", "bool"),
    "attachment_ext": ("attachment_ext", "in"),
    "header": ("header", "contains"),
}

RULE_META_KEYS = {
    "id", "label", "enabled", "all", "any", "except", "except_any", "raw_shorthand", "source_layer", "invalid_raw",
}
CONDITION_KEYS = {"field", "op", "value", "case_sensitive", "header_name"}


def _reject_unknown_keys(raw: dict[str, Any], allowed: set[str]) -> None:
    """A misspelled condition must fail loudly: dropping it would silently widen the rule."""
    unknown = sorted(str(k) for k in raw if k not in allowed)
    if unknown:
        raise ValueError(f"Unknown rule field(s): {', '.join(unknown)}")


def atomic_write_text(path: Path, text: str) -> None:
    """Write via a temp file + rename so a crash never leaves a truncated config."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                # Windows refuses the rename while another reader has the file open
                if attempt == 4:
                    raise
                time.sleep(0.05)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def normalize_folder_path(path: str) -> str:
    """Normalize slash-separated folder paths (e.g. 'team 1\\part 1/' -> 'team 1/part 1')."""
    if not path:
        return ""
    parts = [p.strip() for p in re.split(r"[\\/]+", path) if p.strip()]
    return "/".join(parts)


def make_rule_id(signature: str) -> str:
    digest = hashlib.sha1(signature.encode("utf-8")).hexdigest()[:10]
    return f"r_{digest}"


def canonical_rule_key(entry: RuleEntry) -> str:
    """Return a canonical string representing a rule entry's matcher logic."""
    if entry.invalid_raw is not None:
        return "invalid:" + json.dumps(entry.invalid_raw, sort_keys=True, default=str).lower()
    if entry.raw_shorthand:
        return entry.raw_shorthand.strip().lower()
    parts: list[str] = []
    for bucket_name, atoms in (("all", entry.all), ("any", entry.any), ("except", entry.except_any)):
        for atom in atoms:
            val = atom.value
            if isinstance(val, list):
                val_str = ",".join(sorted(str(v).strip().lower() for v in val))
            else:
                val_str = str(val).strip().lower()
            parts.append(f"{bucket_name}:{atom.field}:{atom.op}:{atom.header_name or ''}:{val_str}")
    return "|".join(parts) or (entry.label or entry.id).strip().lower()


def rule_display_label(entry: RuleEntry) -> str:
    if entry.label:
        return entry.label
    if entry.raw_shorthand:
        return entry.raw_shorthand
    atoms = entry.all or entry.any
    if not atoms:
        return entry.id or "(empty rule)"
    pieces = []
    for atom in atoms[:2]:
        val = ", ".join(atom.value) if isinstance(atom.value, list) else str(atom.value)
        if atom.field in ("from", "from_domain") and atom.op in ("equals", "contains"):
            pieces.append(val)
        elif atom.op == "in_var":
            pieces.append(f"{atom.field}: ${val}")
        elif atom.op == "regex":
            pieces.append(f"/{val}/")
        else:
            pieces.append(f"{atom.field}: {val}")
    if len(atoms) > 2:
        pieces.append(f"+{len(atoms) - 2}")
    return " & ".join(pieces)


def _parse_condition_dict(raw: dict[str, Any]) -> list[ConditionAtom]:
    """Parse either canonical {field, op, value} or shorthand {from: ..., subject: ...}."""
    if "field" in raw:
        _reject_unknown_keys(raw, CONDITION_KEYS)
        val = raw.get("value", "")
        op = raw.get("op")
        if not op:
            if isinstance(val, str) and val.startswith("$"):
                op = "in_var"
                val = val[1:]
            elif isinstance(val, list):
                op = "in"
            elif isinstance(val, bool):
                op = "bool"
            else:
                op = "contains" if raw["field"] in ("subject", "body", "to", "cc", "to_cc") else "equals"
        return [
            ConditionAtom(
                field=raw["field"],
                op=op,
                value=val,
                case_sensitive=bool(raw.get("case_sensitive", False)),
                header_name=raw.get("header_name"),
            )
        ]

    _reject_unknown_keys(raw, set(SHORTHAND_FIELD_OPS))
    atoms: list[ConditionAtom] = []
    for key, val in raw.items():
        field, default_op = SHORTHAND_FIELD_OPS[key]
        op = default_op
        parsed_val = val
        header_name = None

        if key == "header" and isinstance(val, dict):
            for h_name, h_val in val.items():
                atoms.append(
                    ConditionAtom(field="header", op="contains", value=str(h_val), header_name=str(h_name))
                )
            continue

        if isinstance(val, str) and val.startswith("$"):
            op = "in_var"
            parsed_val = val[1:]
        elif isinstance(val, list):
            if field == "attachment_ext":
                op = "in"
                parsed_val = [str(v).lower() if str(v).startswith(".") else f".{str(v).lower()}" for v in val]
            else:
                op = "in"
                parsed_val = [str(v) for v in val]
        elif field == "has_attachment":
            op = "bool"
            parsed_val = bool(val)
        elif field == "attachment_ext" and isinstance(val, str):
            op = "in"
            ext = val.lower() if val.startswith(".") else f".{val.lower()}"
            parsed_val = [ext]
        elif field == "from" and isinstance(val, str) and "@" not in val and not val.startswith("{{"):
            op = "contains"

        atoms.append(ConditionAtom(field=field, op=op, value=parsed_val, header_name=header_name))
    return atoms


def _parse_condition_group(items: Any, group: str) -> list[ConditionAtom]:
    if items is None:
        return []
    if isinstance(items, (dict, str)):
        items = [items]
    if not isinstance(items, list):
        raise ValueError(f"`{group}` must be a list of conditions.")
    atoms: list[ConditionAtom] = []
    for item in items:
        if isinstance(item, ConditionAtom):
            atoms.append(item)
        elif isinstance(item, dict):
            atoms.extend(_parse_condition_dict(item))
        elif isinstance(item, str):
            atoms.extend(parse_rule_entry(item).all)
        else:
            raise ValueError(f"Invalid condition in `{group}`: {item!r}")
    return atoms


def parse_rule_entry_lenient(raw: Any, source_layer: str = "personal", strict: bool = False) -> RuleEntry:
    """Like `parse_rule_entry`, but a broken rule is kept disabled so the rest of the file still loads."""
    try:
        return parse_rule_entry(raw, source_layer=source_layer)
    except ValueError as exc:
        name = str(raw.get("label") or "") if isinstance(raw, dict) else ""
        if strict:
            raise ValueError(f"Rule {name or raw!r}: {exc}") from exc
        entry = RuleEntry(
            label=f"[INVALID] {name or str(raw)[:60]}",
            enabled=False,
            invalid_raw=raw if raw is not None else "",
            source_layer=source_layer,  # type: ignore[arg-type]
        )
        entry.id = make_rule_id(canonical_rule_key(entry))
        return entry


def parse_rule_entry(raw: Any, source_layer: str = "personal") -> RuleEntry:
    """Parse a shorthand string or dict into a normalized RuleEntry."""
    if isinstance(raw, RuleEntry):
        entry = raw.model_copy(deep=True)
        if not entry.id:
            entry.id = make_rule_id(canonical_rule_key(entry))
        return entry

    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("@"):
            atom = ConditionAtom(field="from_domain", op="equals", value=text.lower())
        elif text.startswith("$"):
            atom = ConditionAtom(field="from_domain", op="in_var", value=text[1:])
        elif "@" in text or text.startswith("{{"):
            atom = ConditionAtom(field="from", op="equals", value=text if text.startswith("{{") else text.lower())
        else:
            atom = ConditionAtom(field="from", op="contains", value=text)
        entry = RuleEntry(
            label=text,
            all=[atom],
            raw_shorthand=text,
            source_layer=source_layer,  # type: ignore[arg-type]
        )
        entry.id = make_rule_id(canonical_rule_key(entry))
        return entry

    if isinstance(raw, dict):
        all_atoms: list[ConditionAtom] = []
        any_atoms: list[ConditionAtom] = []
        except_atoms: list[ConditionAtom] = []

        _reject_unknown_keys(raw, RULE_META_KEYS | set(SHORTHAND_FIELD_OPS))

        # Direct shorthand keys on the rule dict itself go into `all`
        direct_keys = {k: v for k, v in raw.items() if k in SHORTHAND_FIELD_OPS}
        if direct_keys:
            all_atoms.extend(_parse_condition_dict(direct_keys))

        all_atoms.extend(_parse_condition_group(raw.get("all"), "all"))
        any_atoms.extend(_parse_condition_group(raw.get("any"), "any"))
        except_atoms.extend(_parse_condition_group(raw.get("except") or raw.get("except_any"), "except"))

        entry = RuleEntry(
            id=str(raw.get("id") or ""),
            label=raw.get("label"),
            enabled=bool(raw.get("enabled", True)),
            all=all_atoms,
            any=any_atoms,
            except_any=except_atoms,
            raw_shorthand=raw.get("raw_shorthand"),
            source_layer=source_layer,  # type: ignore[arg-type]
        )
        if not entry.id:
            entry.id = make_rule_id(canonical_rule_key(entry))
        return entry

    raise ValueError(f"Unsupported rule entry format: {raw!r}")


def _serialize_atom(atom: ConditionAtom) -> dict[str, Any]:
    if atom.op == "in_var" and atom.field in ("from", "from_domain", "to_cc", "subject"):
        return {atom.field: f"${atom.value}"}
    if atom.field == "subject" and atom.op == "regex" and not atom.case_sensitive:
        return {"regex": atom.value}
    if atom.field == "header" and atom.header_name and atom.op == "contains":
        return {"header": {atom.header_name: atom.value}}
    if (
        not atom.case_sensitive
        and atom.field in SHORTHAND_FIELD_OPS
        and (
            atom.op == SHORTHAND_FIELD_OPS[atom.field][1]
            or (atom.op == "in" and isinstance(atom.value, list))
            or (atom.field == "from" and atom.op == "contains" and "@" not in str(atom.value))
        )
    ):
        return {atom.field: atom.value}
    out: dict[str, Any] = {"field": atom.field, "op": atom.op, "value": atom.value}
    if atom.case_sensitive:
        out["case_sensitive"] = True
    if atom.header_name:
        out["header_name"] = atom.header_name
    return out


def serialize_rule_entry(entry: RuleEntry) -> Any:
    """Serialize a RuleEntry cleanly: shorthand string when simple, minimal dict otherwise."""
    if entry.invalid_raw is not None:
        return entry.invalid_raw
    can_be_shorthand = (
        entry.enabled
        and not entry.any
        and not entry.except_any
        and len(entry.all) == 1
        and not entry.all[0].case_sensitive
    )
    if can_be_shorthand:
        atom = entry.all[0]
        shorthand: Optional[str] = None
        if atom.field == "from" and atom.op == "equals" and isinstance(atom.value, str):
            shorthand = atom.value
        elif atom.field == "from" and atom.op == "contains" and isinstance(atom.value, str) and "@" not in atom.value:
            shorthand = atom.value
        elif atom.field == "from_domain" and atom.op == "equals" and isinstance(atom.value, str):
            shorthand = atom.value if atom.value.startswith("@") else f"@{atom.value}"
        elif atom.field == "from_domain" and atom.op == "in_var" and isinstance(atom.value, str):
            shorthand = f"${atom.value}"

        if shorthand and (not entry.label or entry.label == shorthand):
            return shorthand

    out: dict[str, Any] = {}
    if entry.label:
        out["label"] = entry.label
    if not entry.enabled:
        out["enabled"] = False

    if entry.all and not entry.any and len(entry.all) == 1:
        serialized = _serialize_atom(entry.all[0])
        if "field" not in serialized:
            out.update(serialized)
        else:
            out["all"] = [serialized]
    else:
        if entry.all:
            out["all"] = [_serialize_atom(a) for a in entry.all]
        if entry.any:
            out["any"] = [_serialize_atom(a) for a in entry.any]

    if entry.except_any:
        out["except"] = [_serialize_atom(a) for a in entry.except_any]

    return out


def parse_tree_mapping(raw_tree: Any, source_layer: str = "personal", strict: bool = False) -> list[TreeNode]:
    """Parse nested folder dict ({'team 1': {'part 1': {'_rule': [...]}}}) into TreeNode list."""
    if not raw_tree:
        return []
    if isinstance(raw_tree, list):
        return [TreeNode.model_validate(item) for item in raw_tree]
    if not isinstance(raw_tree, dict):
        raise ValueError("`tree` must be a YAML mapping of folder names.")

    nodes: list[TreeNode] = []
    for folder_name, body in raw_tree.items():
        if str(folder_name).startswith("_"):
            continue
        body_dict = body if isinstance(body, dict) else {}

        raw_rules = body_dict.get("_rule")
        if raw_rules is None:
            raw_rules = body_dict.get("_rules")
        rules: list[RuleEntry] = []
        if isinstance(raw_rules, list):
            rules = [parse_rule_entry_lenient(r, source_layer=source_layer, strict=strict) for r in raw_rules]
        elif raw_rules is not None:
            rules = [parse_rule_entry_lenient(raw_rules, source_layer=source_layer, strict=strict)]

        raw_actions = body_dict.get("_actions")
        actions = ActionConfig.model_validate(raw_actions) if isinstance(raw_actions, dict) else ActionConfig()

        child_mapping = {k: v for k, v in body_dict.items() if not str(k).startswith("_")}
        children = parse_tree_mapping(child_mapping, source_layer=source_layer, strict=strict)

        nodes.append(
            TreeNode(
                name=str(folder_name).strip(),
                enabled=bool(body_dict.get("_enabled", True)),
                priority=body_dict.get("_priority"),
                inherit_parent=bool(body_dict.get("_inherit_parent", False)),
                rules=rules,
                actions=actions,
                children=children,
                remapped_folder=normalize_folder_path(str(body_dict.get("_remap_folder") or "")) or None,
                source_layer=source_layer,  # type: ignore[arg-type]
            )
        )
    return nodes


def serialize_tree_nodes(nodes: list[TreeNode]) -> dict[str, Any]:
    """Serialize TreeNode list back into clean nested Tree-as-Rule YAML mapping."""
    result: dict[str, Any] = {}
    default_actions = ActionConfig()
    for node in nodes:
        body: dict[str, Any] = {}
        if not node.enabled:
            body["_enabled"] = False
        if node.priority is not None:
            body["_priority"] = node.priority
        if node.inherit_parent:
            body["_inherit_parent"] = True
        if node.remapped_folder:
            body["_remap_folder"] = node.remapped_folder
        if node.rules:
            body["_rule"] = [serialize_rule_entry(r) for r in node.rules]

        action_diff: dict[str, Any] = {}
        for field_name in ("move_to_folder", "copy_instead", "mark_read", "flag", "category", "stop_processing"):
            val = getattr(node.actions, field_name)
            if val != getattr(default_actions, field_name):
                action_diff[field_name] = val
        if action_diff:
            body["_actions"] = action_diff

        if node.children:
            body.update(serialize_tree_nodes(node.children))

        result[node.name] = body
    return result


def parse_rules_yaml(yaml_text: str, source_layer: str = "personal", strict: bool = False) -> RulesDocument:
    """Parse a YAML string into a RulesDocument.

    Also accepts bare tree-only YAML (e.g. directly starting with `team 1:`) for convenience!
    With `strict=True` an invalid rule raises; otherwise it is kept but disabled.
    """
    raw = yaml.safe_load(yaml_text) or {}
    if not isinstance(raw, dict):
        raise ValueError("YAML root must be a mapping.")

    top_known = {"schema_version", "metadata", "variables", "team_sources", "overrides", "tree"}
    if "tree" not in raw and not any(k in raw for k in ("metadata", "team_sources", "overrides")):
        # Bare tree shorthand file!
        raw_tree = {k: v for k, v in raw.items() if k not in top_known}
        return RulesDocument(tree=parse_tree_mapping(raw_tree, source_layer=source_layer, strict=strict))

    metadata = TreeMetadata.model_validate(raw.get("metadata") or {})
    variables = raw.get("variables") or {}
    team_sources = [TeamSource.model_validate(ts) for ts in (raw.get("team_sources") or [])]

    overrides: dict[str, BranchOverride] = {}
    for raw_path, raw_ov in (raw.get("overrides") or {}).items():
        if not isinstance(raw_ov, dict):
            continue
        norm_path = normalize_folder_path(str(raw_path))
        add_rules = [
            parse_rule_entry_lenient(r, source_layer="team_override", strict=strict)
            for r in (raw_ov.get("add_rules") or [])
        ]
        remove_rules = [str(x).strip() for x in (raw_ov.get("remove_rules") or [])]
        overrides[norm_path] = BranchOverride(
            enabled=raw_ov.get("enabled"),
            remap_folder=normalize_folder_path(raw_ov["remap_folder"]) if raw_ov.get("remap_folder") else None,
            priority=raw_ov.get("priority"),
            inherit_parent=raw_ov.get("inherit_parent"),
            actions=ActionConfig.model_validate(raw_ov["actions"]) if isinstance(raw_ov.get("actions"), dict) else None,
            add_rules=add_rules,
            remove_rules=remove_rules,
        )

    tree = parse_tree_mapping(raw.get("tree") or {}, source_layer=source_layer, strict=strict)
    return RulesDocument(
        schema_version=int(raw.get("schema_version", 1)),
        metadata=metadata,
        variables=variables,
        team_sources=team_sources,
        overrides=overrides,
        tree=tree,
    )


def dump_rules_yaml(doc: RulesDocument, include_team_sources: bool = True) -> str:
    """Serialize a RulesDocument into clean, readable, UTF-8 YAML."""
    payload: dict[str, Any] = {
        "schema_version": doc.schema_version,
        "metadata": {
            "name": doc.metadata.name,
            **({"description": doc.metadata.description} if doc.metadata.description else {}),
            **({"author": doc.metadata.author} if doc.metadata.author else {}),
            "version": doc.metadata.version,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        },
    }
    if doc.variables:
        payload["variables"] = doc.variables
    if include_team_sources and doc.team_sources:
        payload["team_sources"] = [ts.model_dump() for ts in doc.team_sources]
    if include_team_sources and doc.overrides:
        ov_dict: dict[str, Any] = {}
        for path, ov in doc.overrides.items():
            entry: dict[str, Any] = {}
            if ov.enabled is not None:
                entry["enabled"] = ov.enabled
            if ov.remap_folder:
                entry["remap_folder"] = ov.remap_folder
            if ov.priority is not None:
                entry["priority"] = ov.priority
            if ov.inherit_parent is not None:
                entry["inherit_parent"] = ov.inherit_parent
            if ov.actions is not None:
                entry["actions"] = ov.actions.model_dump()
            if ov.add_rules:
                entry["add_rules"] = [serialize_rule_entry(r) for r in ov.add_rules]
            if ov.remove_rules:
                entry["remove_rules"] = ov.remove_rules
            if entry:
                ov_dict[path] = entry
        if ov_dict:
            payload["overrides"] = ov_dict
    payload["tree"] = serialize_tree_nodes(doc.tree)
    return yaml.safe_dump(payload, sort_keys=False, allow_unicode=True, indent=2, width=110)


def load_rules_document(path: Path, source_layer: str = "personal") -> RulesDocument:
    if not path.exists():
        return RulesDocument()
    return parse_rules_yaml(path.read_text(encoding="utf-8"), source_layer=source_layer)


def save_rules_document(path: Path, doc: RulesDocument, include_team_sources: bool = True) -> None:
    atomic_write_text(path, dump_rules_yaml(doc, include_team_sources=include_team_sources))


def load_storage_config(path: Path) -> StorageLocalConfig:
    if not path.exists():
        return StorageLocalConfig()
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return StorageLocalConfig.model_validate(raw)


def save_storage_config(path: Path, config: StorageLocalConfig) -> None:
    data = config.model_dump(mode="json")
    atomic_write_text(path, yaml.safe_dump(data, sort_keys=False, allow_unicode=True, indent=2))


# ---------------------------------------------------------------------------
# Tree traversal & mutation helpers
# ---------------------------------------------------------------------------

def iter_tree(
    nodes: list[TreeNode],
    prefix: str = "",
    parents: Optional[list[TreeNode]] = None,
) -> Iterator[tuple[str, TreeNode, int, list[TreeNode]]]:
    """Depth-first iterator yielding (folder_path, node, depth_1based, parent_chain)."""
    chain = parents or []
    for node in nodes:
        path = f"{prefix}/{node.name}" if prefix else node.name
        depth = len(chain) + 1
        yield path, node, depth, list(chain)
        if node.children:
            yield from iter_tree(node.children, prefix=path, parents=[*chain, node])


def find_node(nodes: list[TreeNode], folder_path: str) -> Optional[TreeNode]:
    norm = normalize_folder_path(folder_path)
    if not norm:
        return None
    parts = norm.split("/")
    current_list = nodes
    found: Optional[TreeNode] = None
    for part in parts:
        found = next((n for n in current_list if n.name.lower() == part.lower()), None)
        if found is None:
            return None
        current_list = found.children
    return found


def ensure_tree_path(nodes: list[TreeNode], folder_path: str, source_layer: str = "personal") -> TreeNode:
    norm = normalize_folder_path(folder_path)
    if not norm:
        raise ValueError("Folder path cannot be empty.")
    parts = norm.split("/")
    current_list = nodes
    node: Optional[TreeNode] = None
    for part in parts:
        node = next((n for n in current_list if n.name.lower() == part.lower()), None)
        if node is None:
            node = TreeNode(name=part, source_layer=source_layer)  # type: ignore[arg-type]
            current_list.append(node)
        current_list = node.children
    assert node is not None
    return node


def add_folder(nodes: list[TreeNode], parent_path: str, folder_name: str) -> TreeNode:
    """Create a folder (or nested path like 'team 2/part 1') under parent_path."""
    segments = [s.strip() for s in re.split(r"[\\/]+", folder_name or "") if s.strip()]
    if not segments or any(seg.startswith("_") for seg in segments):
        raise ValueError("Folder name cannot be empty or start with '_'.")

    parent_norm = normalize_folder_path(parent_path)
    if len(segments) > 1:
        full_path = f"{parent_norm}/{'/'.join(segments)}" if parent_norm else "/".join(segments)
        if find_node(nodes, full_path) is not None:
            raise ValueError(f"Folder '{full_path}' already exists.")
        return ensure_tree_path(nodes, full_path)

    clean_name = segments[0]
    target_list = nodes
    if parent_norm:
        parent = find_node(nodes, parent_norm)
        if parent is None:
            raise ValueError(f"Parent folder not found: {parent_path}")
        target_list = parent.children
    if any(n.name.lower() == clean_name.lower() for n in target_list):
        raise ValueError(f"Folder '{clean_name}' already exists here.")
    new_node = TreeNode(name=clean_name)
    target_list.append(new_node)
    return new_node


def rename_folder(nodes: list[TreeNode], folder_path: str, new_name: str) -> TreeNode:
    clean_name = new_name.strip().replace("/", "-").replace("\\", "-")
    if not clean_name or clean_name.startswith("_"):
        raise ValueError("New folder name cannot be empty or start with '_'.")
    norm = normalize_folder_path(folder_path)
    parts = norm.split("/")
    parent_path = "/".join(parts[:-1])
    siblings = find_node(nodes, parent_path).children if parent_path else nodes  # type: ignore[union-attr]
    node = find_node(nodes, norm)
    if node is None:
        raise ValueError(f"Folder not found: {folder_path}")
    if any(n is not node and n.name.lower() == clean_name.lower() for n in siblings):
        raise ValueError(f"A sibling folder named '{clean_name}' already exists.")
    node.name = clean_name
    return node


def _detach_node(nodes: list[TreeNode], folder_path: str) -> Optional[TreeNode]:
    norm = normalize_folder_path(folder_path)
    parts = norm.split("/")
    if not parts or not parts[0]:
        return None
    if len(parts) == 1:
        for idx, n in enumerate(nodes):
            if n.name.lower() == parts[0].lower():
                return nodes.pop(idx)
        return None
    parent = find_node(nodes, "/".join(parts[:-1]))
    if parent is None:
        return None
    for idx, n in enumerate(parent.children):
        if n.name.lower() == parts[-1].lower():
            return parent.children.pop(idx)
    return None


def delete_folder(nodes: list[TreeNode], folder_path: str) -> bool:
    return _detach_node(nodes, folder_path) is not None


def move_folder(nodes: list[TreeNode], source_path: str, target_parent_path: str) -> TreeNode:
    src = normalize_folder_path(source_path)
    dst = normalize_folder_path(target_parent_path)
    if not src:
        raise ValueError("Invalid source folder path.")
    if dst == src or dst.startswith(src + "/"):
        raise ValueError("Cannot move a folder into itself or one of its subfolders.")
    node = find_node(nodes, src)
    if node is None:
        raise ValueError(f"Folder not found: {src}")
    parent = find_node(nodes, dst) if dst else None
    if dst and parent is None:
        raise ValueError(f"Target folder not found in your own rules: {dst}")
    target_list = parent.children if parent is not None else nodes
    if any(n is not node and n.name.lower() == node.name.lower() for n in target_list):
        raise ValueError(f"Target folder already contains '{node.name}'.")
    detached = _detach_node(nodes, src)
    assert detached is not None
    target_list.append(detached)
    return detached


def move_rule_between_folders(nodes: list[TreeNode], source_path: str, rule_id: str, target_path: str) -> RuleEntry:
    src_node = find_node(nodes, source_path)
    dst_node = find_node(nodes, target_path)
    if src_node is None:
        raise ValueError(f"Source folder not found: {source_path}")
    if dst_node is None:
        raise ValueError(f"Target folder not found: {target_path}")
    found_idx = next((i for i, r in enumerate(src_node.rules) if r.id == rule_id), None)
    if found_idx is None:
        raise ValueError(f"Rule '{rule_id}' not found in '{source_path}'.")
    rule = src_node.rules.pop(found_idx)
    if not any(canonical_rule_key(r) == canonical_rule_key(rule) for r in dst_node.rules):
        dst_node.rules.append(rule)
    return rule


# ---------------------------------------------------------------------------
# 2-Layer Merge (Team + Personal + Overrides)
# ---------------------------------------------------------------------------

def _merge_node_lists(target: list[TreeNode], incoming: list[TreeNode]) -> None:
    for inc in incoming:
        existing = next((n for n in target if n.name.lower() == inc.name.lower()), None)
        if existing is None:
            target.append(inc.model_copy(deep=True))
            continue
        existing_keys = {canonical_rule_key(r) for r in existing.rules}
        for r in inc.rules:
            if canonical_rule_key(r) not in existing_keys:
                existing.rules.append(r.model_copy(deep=True))
                existing_keys.add(canonical_rule_key(r))
        if inc.priority is not None:
            existing.priority = inc.priority
        if inc.inherit_parent:
            existing.inherit_parent = True
        if inc.actions != ActionConfig():
            existing.actions = inc.actions.model_copy(deep=True)
        if inc.remapped_folder:
            existing.remapped_folder = inc.remapped_folder
        if inc.source_layer == "personal" and not inc.enabled:
            existing.enabled = False
        if inc.source_layer == "personal" and existing.source_layer == "team":
            existing.source_layer = "team_override"
        _merge_node_lists(existing.children, inc.children)


def build_effective_document(
    personal_doc: RulesDocument,
    base_dir: Optional[Path] = None,
) -> tuple[RulesDocument, list[str]]:
    """Combine enabled team YAML sources + personal overrides + personal tree.

    Returns (effective_doc, warnings).
    """
    warnings: list[str] = []
    merged_vars: dict[str, Any] = {}
    merged_tree: list[TreeNode] = []

    for src in personal_doc.team_sources:
        if not src.enabled:
            continue
        src_path = Path(src.path)
        if not src_path.is_absolute() and base_dir is not None:
            src_path = (base_dir / src_path).resolve()
        if not src_path.exists():
            warnings.append(f"Team YAML source '{src.name}' not found: {src.path}")
            continue
        try:
            team_doc = load_rules_document(src_path, source_layer="team")
            merged_vars.update(team_doc.variables)
            _merge_node_lists(merged_tree, team_doc.tree)
        except Exception as exc:
            warnings.append(f"Failed to read Team YAML '{src.name}': {exc}")

    # Apply branch-level personal overrides to the team tree
    for branch_path, ov in personal_doc.overrides.items():
        node = find_node(merged_tree, branch_path)
        if node is None:
            warnings.append(f"Override '{branch_path}' does not match any branch in Team YAML.")
            continue
        node.source_layer = "team_override"
        if ov.enabled is not None:
            node.enabled = ov.enabled
        if ov.priority is not None:
            node.priority = ov.priority
        if ov.inherit_parent is not None:
            node.inherit_parent = ov.inherit_parent
        if ov.actions is not None:
            node.actions = ov.actions.model_copy(deep=True)
        if ov.remap_folder:
            node.remapped_folder = normalize_folder_path(ov.remap_folder)
        if ov.remove_rules:
            remove_set = {x.strip().lower() for x in ov.remove_rules}
            node.rules = [
                r
                for r in node.rules
                if r.id.lower() not in remove_set
                and (r.label or "").strip().lower() not in remove_set
                and canonical_rule_key(r) not in remove_set
            ]
        if ov.add_rules:
            existing_keys = {canonical_rule_key(r) for r in node.rules}
            for r in ov.add_rules:
                if canonical_rule_key(r) not in existing_keys:
                    rc = r.model_copy(deep=True)
                    rc.source_layer = "team_override"
                    node.rules.append(rc)
                    existing_keys.add(canonical_rule_key(rc))

    # Merge personal variables & personal tree on top
    merged_vars.update(personal_doc.variables)
    personal_tree_copy = [n.model_copy(deep=True) for n in personal_doc.tree]
    _merge_node_lists(merged_tree, personal_tree_copy)

    for fpath, node, _, _ in iter_tree(merged_tree):
        for r in node.rules:
            if r.invalid_raw is not None:
                warnings.append(f"Rule in '{fpath}' is invalid and has been disabled: {r.invalid_raw}")

    effective = RulesDocument(
        schema_version=personal_doc.schema_version,
        metadata=personal_doc.metadata.model_copy(deep=True),
        variables=merged_vars,
        team_sources=list(personal_doc.team_sources),
        overrides=copy.deepcopy(personal_doc.overrides),
        tree=merged_tree,
    )
    return effective, warnings


# ---------------------------------------------------------------------------
# Export Branch (with Privacy Sanitizer) & Import Diff / Apply
# ---------------------------------------------------------------------------

def _collect_used_vars(nodes: list[TreeNode]) -> set[str]:
    used: set[str] = set()
    for _, node, _, _ in iter_tree(nodes):
        for rule in node.rules:
            for atom in [*rule.all, *rule.any, *rule.except_any]:
                if atom.op == "in_var" and isinstance(atom.value, str):
                    used.add(atom.value)
    return used


def _sanitize_nodes(nodes: list[TreeNode], me_email: str) -> int:
    """Replace occurrences of personal `me_email` with `{{ME}}`."""
    if not me_email:
        return 0
    me_low = me_email.strip().lower()
    replaced = 0
    for _, node, _, _ in iter_tree(nodes):
        for rule in node.rules:
            if rule.raw_shorthand and rule.raw_shorthand.strip().lower() == me_low:
                rule.raw_shorthand = "{{ME}}"
            if rule.label and rule.label.strip().lower() == me_low:
                rule.label = "{{ME}}"
            for atom in [*rule.all, *rule.any, *rule.except_any]:
                if isinstance(atom.value, str) and atom.value.strip().lower() == me_low:
                    atom.value = "{{ME}}"
                    replaced += 1
                elif isinstance(atom.value, list):
                    new_list = []
                    for v in atom.value:
                        if str(v).strip().lower() == me_low:
                            new_list.append("{{ME}}")
                            replaced += 1
                        else:
                            new_list.append(v)
                    atom.value = new_list
    return replaced


def export_branch_yaml(
    doc: RulesDocument,
    branch_path: str = "",
    sanitize_me: bool = True,
    me_email: str = "",
    export_name: Optional[str] = None,
    author: str = "",
) -> tuple[str, int]:
    """Export either the full tree or a single branch into a clean shareable YAML string."""
    norm = normalize_folder_path(branch_path)
    if norm:
        target = find_node(doc.tree, norm)
        if target is None:
            raise ValueError(f"Không tìm thấy nhánh '{branch_path}' để xuất.")
        export_nodes = [target.model_copy(deep=True)]
    else:
        export_nodes = [n.model_copy(deep=True) for n in doc.tree]

    # Invalid rules cannot be sanitized reliably, so never share them
    for _, node, _, _ in iter_tree(export_nodes):
        node.rules = [r for r in node.rules if r.invalid_raw is None]

    sanitized_count = _sanitize_nodes(export_nodes, me_email) if sanitize_me else 0
    used_vars = _collect_used_vars(export_nodes)
    export_vars = {k: v for k, v in doc.variables.items() if k in used_vars}

    out_doc = RulesDocument(
        schema_version=doc.schema_version,
        metadata=TreeMetadata(
            name=export_name or (f"{doc.metadata.name} — {norm}" if norm else doc.metadata.name),
            description=f"Exported branch: {norm or 'ALL'}",
            author=author or doc.metadata.author,
            version=doc.metadata.version,
        ),
        variables=export_vars,
        tree=export_nodes,
    )
    return dump_rules_yaml(out_doc, include_team_sources=False), sanitized_count


def preview_import_yaml(
    current_doc: RulesDocument,
    yaml_text: str,
    mount_under: str = "",
) -> ImportDiffReport:
    """Compute a detailed diff preview before applying an imported YAML file."""
    imported = parse_rules_yaml(yaml_text, source_layer="personal", strict=True)
    mount_norm = normalize_folder_path(mount_under)

    # Index existing folders & rule keys across the entire current tree
    existing_folders: set[str] = set()
    existing_rule_locations: dict[str, set[str]] = {}
    for fpath, node, _, _ in iter_tree(current_doc.tree):
        existing_folders.add(fpath.lower())
        for r in node.rules:
            existing_rule_locations.setdefault(canonical_rule_key(r), set()).add(fpath)

    items: list[BranchDiffItem] = []
    new_folders: list[str] = []
    new_rules_count = 0
    unchanged_count = 0
    conflict_count = 0

    for rel_path, node, _, _ in iter_tree(imported.tree):
        dest_path = f"{mount_norm}/{rel_path}" if mount_norm else rel_path
        if dest_path.lower() not in existing_folders:
            new_folders.append(dest_path)
            items.append(
                BranchDiffItem(
                    folder_path=dest_path,
                    change_type="new_folder",
                    detail="New folder will be created",
                )
            )
        for r in node.rules:
            rkey = canonical_rule_key(r)
            rlabel = rule_display_label(r)
            locs = existing_rule_locations.get(rkey, set())
            if any(loc.lower() == dest_path.lower() for loc in locs):
                unchanged_count += 1
                items.append(
                    BranchDiffItem(
                        folder_path=dest_path,
                        change_type="unchanged",
                        rule_label=rlabel,
                        detail="Already exists identically",
                    )
                )
            elif locs:
                conflict_count += 1
                items.append(
                    BranchDiffItem(
                        folder_path=dest_path,
                        change_type="conflict",
                        rule_label=rlabel,
                        detail=f"Condition already exists in another folder: {', '.join(sorted(locs))}",
                    )
                )
            else:
                new_rules_count += 1
                items.append(
                    BranchDiffItem(
                        folder_path=dest_path,
                        change_type="new_rule",
                        rule_label=rlabel,
                        detail="Add new rule",
                    )
                )

    return ImportDiffReport(
        source_name=imported.metadata.name,
        mount_under=mount_norm,
        new_folders=new_folders,
        new_rules_count=new_rules_count,
        unchanged_count=unchanged_count,
        conflict_count=conflict_count,
        items=items,
    )


def apply_import_yaml(
    current_doc: RulesDocument,
    yaml_text: str,
    mount_under: str = "",
    strategy: str = "merge",
) -> tuple[RulesDocument, ImportDiffReport]:
    """Apply an imported YAML into `current_doc` using strategy: 'merge' | 'skip_conflicts' | 'overwrite_branch'."""
    diff = preview_import_yaml(current_doc, yaml_text, mount_under=mount_under)
    imported = parse_rules_yaml(yaml_text, source_layer="personal", strict=True)
    updated = current_doc.model_copy(deep=True)
    updated.variables.update(imported.variables)

    mount_norm = normalize_folder_path(mount_under)
    conflict_keys: set[str] = set()
    if strategy == "skip_conflicts":
        for _, node, _, _ in iter_tree(updated.tree):
            for r in node.rules:
                conflict_keys.add(canonical_rule_key(r))

    for rel_path, inc_node, _, _ in iter_tree(imported.tree):
        dest_path = f"{mount_norm}/{rel_path}" if mount_norm else rel_path
        is_new = find_node(updated.tree, dest_path) is None
        target_node = ensure_tree_path(updated.tree, dest_path)
        if is_new or strategy == "overwrite_branch":
            target_node.remapped_folder = inc_node.remapped_folder
            target_node.actions = inc_node.actions.model_copy(deep=True)
            target_node.enabled = inc_node.enabled
            target_node.priority = inc_node.priority
            target_node.inherit_parent = inc_node.inherit_parent
        if strategy == "overwrite_branch":
            target_node.rules = [r.model_copy(deep=True) for r in inc_node.rules]
        else:
            existing_keys = {canonical_rule_key(r) for r in target_node.rules}
            for r in inc_node.rules:
                rkey = canonical_rule_key(r)
                if rkey in existing_keys:
                    continue
                if strategy == "skip_conflicts" and rkey in conflict_keys:
                    continue
                target_node.rules.append(r.model_copy(deep=True))
                existing_keys.add(rkey)
    return updated, diff
