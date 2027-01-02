"""REST endpoints for folder sizes, empty folders and duplicate mail. Progress and cancel use the year split job endpoints."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel, Field

from ..core.cleanup import CleanupManager
from ..core.workspace import WorkspaceManager
from .year_split_routes import _http_errors


class CleanupScanReq(BaseModel):
    store: str


class CleanupRemoveReq(BaseModel):
    scan_job_id: str
    paths: list[str] = Field(default_factory=list)


class CleanupDuplicatesReq(BaseModel):
    scan_job_id: str
    folders: list[str] = Field(default_factory=list)


class CleanupRestoreReq(BaseModel):
    job_id: str


def register_cleanup_routes(app: FastAPI, ws: WorkspaceManager) -> None:
    cleanup = CleanupManager(ws)

    @app.post("/api/cleanup/scan")
    def api_cleanup_scan(req: CleanupScanReq) -> dict[str, Any]:
        with _http_errors():
            return {"job_id": cleanup.start_scan(req.store)}

    @app.post("/api/cleanup/remove-empty")
    def api_cleanup_remove(req: CleanupRemoveReq) -> dict[str, Any]:
        with _http_errors():
            return {"job_id": cleanup.start_remove(req.scan_job_id, req.paths)}

    @app.post("/api/cleanup/find-duplicates")
    def api_cleanup_find_duplicates(req: CleanupScanReq) -> dict[str, Any]:
        with _http_errors():
            return {"job_id": cleanup.start_find_duplicates(req.store)}

    @app.post("/api/cleanup/move-duplicates")
    def api_cleanup_move_duplicates(req: CleanupDuplicatesReq) -> dict[str, Any]:
        with _http_errors():
            return {"job_id": cleanup.start_move_duplicates(req.scan_job_id, req.folders)}

    @app.post("/api/cleanup/restore")
    def api_cleanup_restore(req: CleanupRestoreReq) -> dict[str, Any]:
        with _http_errors():
            return {"restored": cleanup.restore(req.job_id)}
