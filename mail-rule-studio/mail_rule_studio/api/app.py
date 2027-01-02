"""FastAPI application serving the Zero-Build offline UI and local REST endpoints."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..connectors.sandbox import SandboxConnector
from ..core.models import (
    ActionConfig,
    MailMessage,
    RescuedOutlookRule,
    SourceFolderConfig,
    StoreRef,
    TeamSource,
)
from ..core.workspace import WorkspaceManager
from .outlook_rules_routes import register_outlook_rules_routes
from .year_split_routes import register_year_split_routes


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------

class SwitchConnectorReq(BaseModel):
    connector: str


class InferReq(BaseModel):
    mail_ids: list[str] = Field(default_factory=list)
    inline_mails: list[MailMessage] = Field(default_factory=list)
    target_folder_path: str


class CreateFolderReq(BaseModel):
    parent_path: str = ""
    name: str


class UpdateFolderReq(BaseModel):
    folder_path: str
    new_name: Optional[str] = None
    enabled: Optional[bool] = None
    priority: Optional[int] = None
    clear_priority: bool = False
    inherit_parent: Optional[bool] = None
    actions: Optional[ActionConfig] = None
    remap_folder: Optional[str] = None


class MoveFolderReq(BaseModel):
    source_path: str
    target_parent_path: str = ""


class DeleteFolderReq(BaseModel):
    folder_path: str


class AddRulesReq(BaseModel):
    folder_path: str
    rules: list[Any]
    create_subfolder: Optional[str] = None
    inherit_parent: bool = False


class UpdateRuleReq(BaseModel):
    folder_path: str
    rule_id: str
    rule: Any


class DeleteRuleReq(BaseModel):
    folder_path: str
    rule_id: str


class MoveRulePreviewReq(BaseModel):
    source_path: str
    rule_id: str
    target_path: str
    since_date: Optional[str] = None
    include_inbox: bool = False


class MoveRuleReq(BaseModel):
    source_path: str
    rule_id: str
    target_path: str
    migrate_existing: bool = False
    since_date: Optional[str] = None
    include_inbox: bool = False


class SaveYamlReq(BaseModel):
    yaml_text: str


class TeamSourcesReq(BaseModel):
    team_sources: list[TeamSource]


class ExportReq(BaseModel):
    branch_path: str = ""
    sanitize_me: bool = True
    export_name: Optional[str] = None


class ImportPreviewReq(BaseModel):
    yaml_text: str
    mount_under: str = ""


class ImportApplyReq(BaseModel):
    yaml_text: str
    mount_under: str = ""
    strategy: str = "merge"
    provision_folders: bool = True


class ExecuteReq(BaseModel):
    source_store: str = ""
    source_path: str = ""
    only_entry_ids: Optional[list[str]] = None


class MailDetailReq(BaseModel):
    entry_id: str
    store_id: str = ""


class AttachPstReq(BaseModel):
    file_path: str
    display_name: str = ""
    set_active: bool = True
    provision_folders: bool = True


class StorePolicyUpdateReq(BaseModel):
    me: Optional[str] = None
    inbox_limit: Optional[int] = None
    base_dir: Optional[str] = None
    naming_pattern: Optional[str] = None
    display_pattern: Optional[str] = None
    rotate_yearly: Optional[bool] = None
    auto_attach_pst: Optional[bool] = None
    max_size_gb: Optional[float] = None
    warn_ratio: Optional[float] = None
    active_store_name: Optional[str] = None
    active_store_path: Optional[str] = None
    root_subfolder: Optional[str] = None
    source_store: Optional[str] = None
    source_path: Optional[str] = None


class RotateStoreReq(BaseModel):
    new_store_name: Optional[str] = None
    new_store_path: Optional[str] = None
    reason: str = "yearly_or_size_rotation"
    mark_old_corrupted: bool = False
    rebuild_native_rules: bool = False


class RescueScanFoldersReq(BaseModel):
    store_name: str
    apply_to_yaml: bool = False


class RescueImportRulesReq(BaseModel):
    rules: list[RescuedOutlookRule]


class NativeSyncReq(BaseModel):
    dry_run: bool = True


class SimulateErrorReq(BaseModel):
    store_name: str
    corrupted: bool = True


# ---------------------------------------------------------------------------
# FastAPI App Factory
# ---------------------------------------------------------------------------

def create_app(
    data_dir: Optional[Path] = None,
    web_dir: Optional[Path] = None,
    samples_dir: Optional[Path] = None,
    auth_token: Optional[str] = None,
    mode: str = "real",
    sandbox_data_dir: Optional[Path] = None,
) -> FastAPI:
    project_root = Path(__file__).resolve().parents[2]
    resolved_data = data_dir or (project_root / "data")
    resolved_sandbox_data = sandbox_data_dir or (resolved_data.parent / f"{resolved_data.name}_sandbox")
    resolved_web = web_dir or (project_root / "web")
    resolved_samples = samples_dir or (project_root / "samples")

    ws = WorkspaceManager(
        data_dir=resolved_data,
        samples_dir=resolved_samples,
        mode=mode,
        sandbox_data_dir=resolved_sandbox_data,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            ws.close()

    app = FastAPI(title="Mail Rule Studio", version="0.1.0", lifespan=lifespan)
    app.state.workspace = ws
    app.state.auth_token = auth_token

    @app.middleware("http")
    async def local_token_guard(request: Request, call_next: Any) -> Any:
        if auth_token and request.url.path.startswith("/api/"):
            supplied = request.headers.get("X-MRS-Token") or request.query_params.get("token")
            if supplied != auth_token:
                return JSONResponse(status_code=401, content={"detail": "Invalid or missing local session token."})
        return await call_next(request)

    # -------------------------------------------------------------------
    # State & Connector
    # -------------------------------------------------------------------

    @app.get("/api/state")
    def get_state(refresh: bool = False) -> dict[str, Any]:
        return ws.get_full_state(force_refresh_mails=refresh)

    @app.post("/api/connector/switch")
    def switch_connector(req: SwitchConnectorReq) -> dict[str, Any]:
        try:
            status = ws.switch_connector(req.connector)
            return {"status": status, "state": ws.get_full_state()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/workspace/clear")
    def clear_workspace_tree() -> dict[str, Any]:
        ws.clear_workspace_tree()
        return {"ok": True, "state": ws.get_full_state()}

    @app.post("/api/sandbox/reset")
    def reset_sandbox() -> dict[str, Any]:
        conn = ws.get_connector("sandbox")
        if isinstance(conn, SandboxConnector):
            conn.reset_demo_inbox()
        return {"ok": True, "state": ws.get_full_state()}

    @app.post("/api/sandbox/simulate-error")
    def simulate_store_error(req: SimulateErrorReq) -> dict[str, Any]:
        conn = ws.get_connector("sandbox")
        if not isinstance(conn, SandboxConnector):
            raise HTTPException(status_code=400, detail="Chỉ hỗ trợ mô phỏng lỗi trên Sandbox.")
        try:
            store = conn.simulate_store_error(req.store_name, corrupted=req.corrupted)
            return {"store": store.model_dump(), "stores_info": ws.get_enriched_stores()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # -------------------------------------------------------------------
    # Mails, Grab Selected, Upload .eml/.msg, Inference
    # -------------------------------------------------------------------

    @app.get("/api/mails")
    def list_mails(
        source_store: str = "",
        source_path: str = "",
        filter_mode: str = "all",
        search: str = "",
        limit: int = 100,
        refresh: bool = False,
    ) -> dict[str, Any]:
        try:
            conn = ws.get_connector()
            if not conn.get_status().get("connected"):
                return {
                    "total": 0,
                    "filtered": 0,
                    "matched_count": 0,
                    "unmatched_count": 0,
                    "mails": [],
                }
            eff_doc, _ = ws.effective_doc()
            mails = ws.fetch_inbox_mails(
                source_store=source_store,
                source_path=source_path,
                limit=limit,
                force_refresh=refresh,
                include_dropped=True,
            )
            mails = ws.hydrate_for_rules(eff_doc, mails)
            from ..core.rule_engine import run_dry_run as _run_dry_run

            dry_run = _run_dry_run(
                eff_doc,
                mails,
                active_store_name=ws.active_store_name(),
                me_email=ws.storage_config.me,
            ).model_dump()
            hit_map = {item["entry_id"]: item for item in dry_run["items"]}

            q = search.strip().lower()
            rows = []
            for m in mails:
                hit = hit_map.get(m.entry_id, {})
                matched = bool(hit.get("matched"))
                if filter_mode == "unmatched" and matched:
                    continue
                if filter_mode == "matched" and not matched:
                    continue
                if q:
                    blob = f"{m.subject} {m.sender_email} {m.sender_name} {m.body_preview}".lower()
                    if q not in blob:
                        continue
                row = m.model_dump()
                row["match_preview"] = hit
                rows.append(row)

            return {
                "total": len(mails),
                "filtered": len(rows),
                "matched_count": dry_run["matched_count"],
                "unmatched_count": dry_run["unmatched_count"],
                "mails": rows,
            }
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/mails/detail")
    def api_mail_detail(req: MailDetailReq) -> dict[str, Any]:
        try:
            return ws.get_mail_detail(entry_id=req.entry_id, store_id=req.store_id).model_dump()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/mails/open")
    def api_open_mail_in_client(req: MailDetailReq) -> dict[str, Any]:
        try:
            ok = ws.open_mail_in_client(entry_id=req.entry_id, store_id=req.store_id)
            return {"ok": ok}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/mails/grab-selected")
    def grab_selected() -> dict[str, Any]:
        try:
            mails = ws.get_connector().grab_selected_mails()
            for m in mails:
                ws._dropped_mail_cache[m.entry_id] = m
            return {"count": len(mails), "mails": [m.model_dump() for m in mails]}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/mails/upload")
    async def upload_mail_files(
        files: list[UploadFile] = File(...),
        target_folder_path: str = Form(default=""),
    ) -> dict[str, Any]:
        parsed: list[MailMessage] = []
        errors: list[str] = []
        for f in files:
            try:
                raw = await f.read()
                m = ws.ingest_uploaded_mail(f.filename or "dropped.eml", raw)
                parsed.append(m)
            except Exception as exc:
                errors.append(f"{f.filename}: {exc}")

        suggestions = []
        if parsed and target_folder_path.strip():
            suggestions = [
                s.model_dump()
                for s in ws.infer_for_drop(mail_ids=[], target_folder_path=target_folder_path, inline_mails=parsed)
            ]
        return {
            "mails": [m.model_dump() for m in parsed],
            "suggestions": suggestions,
            "errors": errors,
        }

    @app.post("/api/infer")
    def infer_rules(req: InferReq) -> dict[str, Any]:
        try:
            opts = ws.infer_for_drop(
                mail_ids=req.mail_ids,
                target_folder_path=req.target_folder_path,
                inline_mails=req.inline_mails,
            )
            return {"target_folder_path": req.target_folder_path, "options": [o.model_dump() for o in opts]}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # -------------------------------------------------------------------
    # Tree & Rule CRUD + Drag-and-Drop
    # -------------------------------------------------------------------

    @app.post("/api/tree/folder")
    def api_create_folder(req: CreateFolderReq) -> dict[str, Any]:
        try:
            _, created_path = ws.create_folder_node(req.parent_path, req.name)
            return {"ok": True, "folder_path": created_path, "state": ws.get_full_state()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.patch("/api/tree/folder")
    def api_update_folder(req: UpdateFolderReq) -> dict[str, Any]:
        try:
            ws.update_folder_node(
                folder_path=req.folder_path,
                new_name=req.new_name,
                enabled=req.enabled,
                priority=req.priority,
                clear_priority=req.clear_priority,
                inherit_parent=req.inherit_parent,
                actions=req.actions,
                remap_folder=req.remap_folder,
            )
            return {"ok": True, "state": ws.get_full_state()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/tree/folder/move")
    def api_move_folder(req: MoveFolderReq) -> dict[str, Any]:
        try:
            ws.move_folder_node(req.source_path, req.target_parent_path)
            return {"ok": True, "state": ws.get_full_state()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/tree/folder")
    def api_delete_folder(req: DeleteFolderReq) -> dict[str, Any]:
        try:
            ws.remove_folder_node(req.folder_path)
            return {"ok": True, "state": ws.get_full_state()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/tree/rule")
    def api_add_rules(req: AddRulesReq) -> dict[str, Any]:
        try:
            _, target_path = ws.add_rules_to_folder(
                folder_path=req.folder_path,
                raw_rules=req.rules,
                create_subfolder=req.create_subfolder,
                inherit_parent=req.inherit_parent,
            )
            return {"ok": True, "target_folder_path": target_path, "state": ws.get_full_state()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.patch("/api/tree/rule")
    def api_update_rule(req: UpdateRuleReq) -> dict[str, Any]:
        try:
            ws.update_rule_in_folder(req.folder_path, req.rule_id, req.rule)
            return {"ok": True, "state": ws.get_full_state()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/tree/rule")
    def api_delete_rule(req: DeleteRuleReq) -> dict[str, Any]:
        try:
            ws.delete_rule_from_folder(req.folder_path, req.rule_id)
            return {"ok": True, "state": ws.get_full_state()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/tree/rule/move/preview")
    def api_move_rule_preview(req: MoveRulePreviewReq) -> dict[str, Any]:
        try:
            return ws.preview_move_rule(
                source_path=req.source_path,
                rule_id=req.rule_id,
                target_path=req.target_path,
                since_date=req.since_date,
                include_inbox=req.include_inbox,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/tree/rule/move")
    def api_move_rule(req: MoveRuleReq) -> dict[str, Any]:
        try:
            _, migration_summary = ws.move_rule(
                source_path=req.source_path,
                rule_id=req.rule_id,
                target_path=req.target_path,
                migrate_existing=req.migrate_existing,
                since_date=req.since_date,
                include_inbox=req.include_inbox,
            )
            return {
                "ok": True,
                "migration_summary": migration_summary.model_dump() if migration_summary else None,
                "state": ws.get_full_state(),
            }
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/yaml")
    def api_get_yaml() -> dict[str, Any]:
        eff, warnings = ws.effective_doc()
        personal = ws.personal_doc
        from ..core.yaml_store import dump_rules_yaml

        return {
            "effective_yaml": dump_rules_yaml(eff, include_team_sources=True),
            "personal_yaml": dump_rules_yaml(personal, include_team_sources=True),
            "warnings": warnings,
        }

    @app.put("/api/yaml")
    def api_save_yaml(req: SaveYamlReq) -> dict[str, Any]:
        try:
            ws.save_raw_personal_yaml(req.yaml_text)
            return {"ok": True, "state": ws.get_full_state()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid YAML: {exc}") from exc

    # -------------------------------------------------------------------
    # Team 2-Layer Sources, Branch Export & Import Diff
    # -------------------------------------------------------------------

    @app.put("/api/team-sources")
    def api_update_team_sources(req: TeamSourcesReq) -> dict[str, Any]:
        try:
            ws.update_team_sources(req.team_sources)
            return {"ok": True, "state": ws.get_full_state()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/share/export")
    def api_export_yaml(req: ExportReq) -> dict[str, Any]:
        try:
            return ws.export_yaml(
                branch_path=req.branch_path,
                sanitize_me=req.sanitize_me,
                export_name=req.export_name,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/share/import/preview")
    def api_import_preview(req: ImportPreviewReq) -> dict[str, Any]:
        try:
            return ws.preview_import(req.yaml_text, mount_under=req.mount_under).model_dump()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"YAML parse error: {exc}") from exc

    @app.post("/api/share/import/apply")
    def api_import_apply(req: ImportApplyReq) -> dict[str, Any]:
        try:
            res = ws.apply_import(
                yaml_text=req.yaml_text,
                mount_under=req.mount_under,
                strategy=req.strategy,
                provision_folders=req.provision_folders,
            )
            res["state"] = ws.get_full_state()
            return res
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # -------------------------------------------------------------------
    # Dry-Run, Execute Local Runner & 1-Click Undo
    # -------------------------------------------------------------------

    @app.post("/api/execute/dry-run")
    def api_dry_run(req: ExecuteReq) -> dict[str, Any]:
        try:
            return ws.execute_dry_run(source_store=req.source_store, source_path=req.source_path)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/execute/run")
    def api_execute_run(req: ExecuteReq) -> dict[str, Any]:
        try:
            summary = ws.execute_rules(
                source_store=req.source_store,
                source_path=req.source_path,
                only_entry_ids=req.only_entry_ids,
            )
            return {"summary": summary.model_dump(), "state": ws.get_full_state()}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.get("/api/execute/history")
    def api_execute_history() -> dict[str, Any]:
        return {"runs": [r.model_dump() for r in ws.audit.list_runs(limit=25)]}

    @app.post("/api/execute/undo/{run_id}")
    def api_undo_run(run_id: str) -> dict[str, Any]:
        try:
            res = ws.undo_run(run_id)
            res["state"] = ws.get_full_state()
            return res
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # -------------------------------------------------------------------
    # Store Lifecycle: Policy, Provision, Rotate / Failover, Rescue, Native Sync
    # -------------------------------------------------------------------

    @app.get("/api/stores")
    def api_get_stores() -> dict[str, Any]:
        return ws.get_enriched_stores()

    @app.put("/api/stores/policy")
    def api_update_store_policy(req: StorePolicyUpdateReq) -> dict[str, Any]:
        with ws.lock:
            cfg = ws.storage_config
            if req.me is not None:
                cfg.me = req.me.strip()
            if req.inbox_limit is not None:
                cfg.inbox_limit = max(20, min(500, int(req.inbox_limit)))
            if req.base_dir is not None:
                cfg.store_policy.base_dir = req.base_dir.strip()
            if req.naming_pattern is not None:
                cfg.store_policy.naming_pattern = req.naming_pattern.strip()
            if req.display_pattern is not None:
                cfg.store_policy.display_pattern = req.display_pattern.strip()
            if req.rotate_yearly is not None:
                cfg.store_policy.rotate_yearly = req.rotate_yearly
            if req.auto_attach_pst is not None:
                cfg.store_policy.auto_attach_pst = req.auto_attach_pst
            if req.max_size_gb is not None:
                cfg.store_policy.max_size_gb = max(0.5, float(req.max_size_gb))
            if req.warn_ratio is not None:
                cfg.store_policy.warn_ratio = max(0.5, min(0.99, float(req.warn_ratio)))
            if req.active_store_name is not None:
                existing_path = cfg.store_policy.active_store.path if cfg.store_policy.active_store else ""
                # Try to resolve real path from mounted stores
                for st in ws.get_connector().list_stores():
                    if st.name.lower() == req.active_store_name.strip().lower():
                        existing_path = st.file_path
                        break
                cfg.store_policy.active_store = StoreRef(
                    name=req.active_store_name.strip(),
                    path=req.active_store_path if req.active_store_path is not None else existing_path,
                    root_subfolder=(
                        req.root_subfolder
                        if req.root_subfolder is not None
                        else (cfg.store_policy.active_store.root_subfolder if cfg.store_policy.active_store else "")
                    ),
                    status="active",
                )
            elif req.root_subfolder is not None and cfg.store_policy.active_store is not None:
                cfg.store_policy.active_store.root_subfolder = req.root_subfolder.strip()
            if req.source_store is not None:
                cfg.source_folders = [
                    SourceFolderConfig(store=req.source_store.strip(), path=(req.source_path or "Inbox").strip())
                ]
            ws.save_storage(cfg)
        auto_attached = None
        auto_attach_error = None
        try:
            auto_attached = ws.ensure_active_store_attached()
        except Exception as exc:
            auto_attach_error = str(exc)
        ws.invalidate_inbox_cache()
        return {
            "ok": True,
            "auto_attached": auto_attached,
            "auto_attach_error": auto_attach_error,
            "state": ws.get_full_state(force_refresh_mails=True),
        }

    @app.post("/api/stores/attach")
    def api_attach_pst(req: AttachPstReq) -> dict[str, Any]:
        try:
            res = ws.attach_pst_store(
                file_path=req.file_path,
                display_name=req.display_name,
                set_active=req.set_active,
                provision_folders=req.provision_folders,
            )
            res["state"] = ws.get_full_state()
            return res
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/stores/provision")
    def api_provision_folders() -> dict[str, Any]:
        try:
            created = ws.provision_active_store_folders()
            return {"ok": True, "created": created, "count": len(created), "stores_info": ws.get_enriched_stores()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/stores/rotate")
    def api_rotate_store(req: RotateStoreReq) -> dict[str, Any]:
        try:
            res = ws.rotate_store(
                new_store_name=req.new_store_name,
                new_store_path=req.new_store_path,
                reason=req.reason,
                mark_old_corrupted=req.mark_old_corrupted,
                rebuild_native_rules=req.rebuild_native_rules,
            )
            res["state"] = ws.get_full_state()
            return res
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/stores/rescue/scan-folders")
    def api_rescue_scan_folders(req: RescueScanFoldersReq) -> dict[str, Any]:
        try:
            res = ws.rescue_scan_store_folders(req.store_name, apply_to_yaml=req.apply_to_yaml)
            if req.apply_to_yaml:
                res["state"] = ws.get_full_state()
            return res
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/stores/rescue/native-rules")
    def api_rescue_native_rules() -> dict[str, Any]:
        try:
            return ws.rescue_inspect_native_rules()
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/stores/rescue/import-rules")
    def api_rescue_import_rules(req: RescueImportRulesReq) -> dict[str, Any]:
        try:
            res = ws.rescue_import_native_rules(req.rules)
            res["state"] = ws.get_full_state()
            return res
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/stores/native-sync")
    def api_native_sync(req: NativeSyncReq) -> dict[str, Any]:
        try:
            return ws.sync_native_rules(dry_run=req.dry_run)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    register_year_split_routes(app, ws)
    register_outlook_rules_routes(app, ws)

    # -------------------------------------------------------------------
    # Zero-Build Offline Frontend Static Serving
    # -------------------------------------------------------------------

    if resolved_web.exists():
        app.mount("/static", StaticFiles(directory=str(resolved_web)), name="static")

        @app.get("/")
        def serve_index() -> FileResponse:
            return FileResponse(str(resolved_web / "index.html"))

    return app
