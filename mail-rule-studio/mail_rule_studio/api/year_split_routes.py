"""REST endpoints for splitting mail into PST stores by sent year."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator, Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from ..core.workspace import RunBusyError, WorkspaceManager
from ..core.year_split import JobNotFoundError


class YearScanReq(BaseModel):
    store: str
    folder_path: str = ""
    include_subfolders: bool = True


class YearCreateStoreReq(BaseModel):
    year: int
    name: Optional[str] = None
    path: Optional[str] = None
    open_existing: bool = False


class YearMoveReq(BaseModel):
    scan_job_id: str
    targets: dict[str, str] = Field(default_factory=dict)
    arrange_job_id: str = ""


class YearArrangeReq(BaseModel):
    scan_job_id: str


@contextmanager
def _http_errors() -> Iterator[None]:
    try:
        yield
    except JobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RunBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def register_year_split_routes(app: FastAPI, ws: WorkspaceManager) -> None:
    @app.get("/api/year-split/folders")
    def api_year_folders(store: str) -> dict[str, Any]:
        with _http_errors():
            return {"folders": ws.year_split.list_folders(store)}

    @app.post("/api/year-split/scan")
    def api_year_scan(req: YearScanReq) -> dict[str, Any]:
        with _http_errors():
            return {"job_id": ws.year_split.start_scan(req.store, req.folder_path, req.include_subfolders)}

    @app.post("/api/year-split/arrange")
    def api_year_arrange(req: YearArrangeReq) -> dict[str, Any]:
        with _http_errors():
            return {"job_id": ws.year_split.start_arrange(req.scan_job_id)}

    @app.get("/api/year-split/jobs/{job_id}")
    def api_year_job(job_id: str) -> dict[str, Any]:
        with _http_errors():
            return ws.year_split.get_job(job_id).public()

    @app.post("/api/year-split/jobs/{job_id}/cancel")
    def api_year_cancel(job_id: str) -> dict[str, Any]:
        with _http_errors():
            ws.year_split.cancel_job(job_id)
            return {"ok": True}

    @app.post("/api/year-split/create-store")
    def api_year_create_store(req: YearCreateStoreReq) -> dict[str, Any]:
        with _http_errors():
            if req.open_existing:
                return {"store": ws.year_split.open_store(req.path or "")}
            return {"store": ws.year_split.create_store(req.year, req.name or "", req.path or "")}

    @app.post("/api/year-split/move")
    def api_year_move(req: YearMoveReq) -> dict[str, Any]:
        with _http_errors():
            return {"job_id": ws.year_split.start_move(req.scan_job_id, req.targets, req.arrange_job_id)}
