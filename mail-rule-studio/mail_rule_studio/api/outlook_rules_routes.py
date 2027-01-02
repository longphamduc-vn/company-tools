"""REST endpoints for the Outlook rules managed by this app."""

from __future__ import annotations

from typing import Any, Callable

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from ..core import outlook_rules
from ..core.workspace import WorkspaceManager


class ApplyRulesReq(BaseModel):
    token: str


class RunRulesReq(BaseModel):
    rule_names: list[str] = Field(default_factory=list)
    store: str = ""
    folder_path: str = ""


def _call(fn: Callable[..., dict[str, Any]], *args: Any) -> dict[str, Any]:
    try:
        return fn(*args)
    except outlook_rules.StalePreviewError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def register_outlook_rules_routes(app: FastAPI, ws: WorkspaceManager) -> None:
    @app.get("/api/outlook-rules/status")
    def api_outlook_rules_status() -> dict[str, Any]:
        return _call(outlook_rules.get_status, ws)

    @app.post("/api/outlook-rules/preview")
    def api_outlook_rules_preview() -> dict[str, Any]:
        return _call(outlook_rules.get_preview, ws)

    @app.post("/api/outlook-rules/apply")
    def api_outlook_rules_apply(req: ApplyRulesReq) -> dict[str, Any]:
        return _call(outlook_rules.apply_rules, ws, req.token)

    @app.post("/api/outlook-rules/run-now")
    def api_outlook_rules_run_now(req: RunRulesReq) -> dict[str, Any]:
        return _call(outlook_rules.run_rules_now, ws, req.rule_names, req.store, req.folder_path)

    # Neither of these waits for Outlook
    @app.get("/api/outlook-rules/progress")
    def api_outlook_rules_progress() -> dict[str, Any]:
        return {"progress": ws.get_connector().rules_progress}

    @app.post("/api/outlook-rules/stop")
    def api_outlook_rules_stop() -> dict[str, Any]:
        ws.get_connector().rules_stop = True
        return {"ok": True}

    @app.get("/api/outlook-rules/capabilities")
    def api_outlook_rules_capabilities() -> dict[str, Any]:
        return outlook_rules.get_capabilities()
