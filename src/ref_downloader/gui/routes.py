"""FastAPI REST and SSE routes for the ref-downloader interactive GUI."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse

from ref_downloader import APP_NAME, __version__
from ref_downloader.cli import run_doctor_checks


async def _check_browser_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin is not None and origin != f"{request.url.scheme}://{request.url.netloc}":
        raise HTTPException(status_code=403, detail="Use the GUI from its own origin")


router = APIRouter(dependencies=[Depends(_check_browser_origin)])

_STATIC_DIR = Path(__file__).resolve().parent / "static"


def _get_manager(request: Request):
    return request.app.state.session_manager


async def _read_json_body(request: Request, *, allow_empty: bool = False) -> dict[str, Any]:
    raw = await request.body()
    if not raw or not raw.strip():
        if allow_empty:
            return {}
        raise HTTPException(status_code=400, detail="Request body must be valid JSON")
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON body: {exc}") from exc
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    return parsed


@router.get("/", response_class=HTMLResponse)
async def index_page() -> Response:
    html_path = _STATIC_DIR / "index.html"
    if not html_path.is_file():
        raise HTTPException(status_code=404, detail="index.html not found")
    return HTMLResponse(
        content=html_path.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/static/alpine.min.js")
async def alpine_js() -> Response:
    js_path = _STATIC_DIR / "alpine.min.js"
    if not js_path.is_file():
        raise HTTPException(status_code=404, detail="alpine.min.js not found")
    return Response(
        content=js_path.read_bytes(),
        media_type="application/javascript; charset=utf-8",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@router.get("/api/health")
async def api_health(request: Request) -> JSONResponse:
    manager = _get_manager(request)
    return JSONResponse(
        {
            "ok": True,
            "app": APP_NAME,
            "version": __version__,
            "run_state": manager.run_state,
        }
    )


@router.get("/api/events")
async def sse_events(request: Request, once: bool = Query(default=False)) -> StreamingResponse:
    manager = _get_manager(request)
    loop = asyncio.get_running_loop()
    sub_queue = manager.event_bus.subscribe(loop=loop, maxsize=1000)

    async def _stream():
        idle_ticks = 0
        try:
            snap = manager.snapshot_state()
            yield f"event: state\ndata: {json.dumps(snap, ensure_ascii=False, default=str)}\n\n"
            if once:
                return
            while True:
                if await request.is_disconnected():
                    break
                try:
                    evt = await asyncio.wait_for(sub_queue.get(), timeout=1.0)
                    idle_ticks = 0
                    if evt.get("_closed") or evt.get("action") == "server_closing":
                        break
                    evt_name = str(evt.get("action") or "message")
                    yield f"event: {evt_name}\ndata: {json.dumps(evt, ensure_ascii=False, default=str)}\n\n"
                except asyncio.TimeoutError:
                    idle_ticks += 1
                    if idle_ticks >= 15:
                        idle_ticks = 0
                        yield ": keepalive\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            manager.event_bus.unsubscribe(sub_queue)

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/api/state")
async def get_state(request: Request) -> JSONResponse:
    manager = _get_manager(request)
    return JSONResponse(manager.snapshot_state())


@router.post("/api/preview")
async def api_preview(request: Request) -> JSONResponse:
    manager = _get_manager(request)
    body = await _read_json_body(request, allow_empty=False)
    try:
        res = await manager.preview(body)
        return JSONResponse(res)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc


@router.post("/api/run")
async def api_run(request: Request) -> JSONResponse:
    manager = _get_manager(request)
    body = await _read_json_body(request, allow_empty=False)
    try:
        res = await manager.start_run(body)
        return JSONResponse(res)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/retry")
async def api_retry(request: Request) -> JSONResponse:
    manager = _get_manager(request)
    body = await _read_json_body(request, allow_empty=True)
    try:
        res = await manager.start_retry(body)
        return JSONResponse(res)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/focus/{ref_id}")
async def api_focus_ref(request: Request, ref_id: int) -> JSONResponse:
    manager = _get_manager(request)
    focused = await manager.focus_ref(ref_id)
    return JSONResponse({"ok": True, "ref_id": ref_id, "focused": focused})


@router.post("/api/pause")
async def api_pause(request: Request) -> JSONResponse:
    manager = _get_manager(request)
    return JSONResponse(manager.pause())


@router.post("/api/resume")
async def api_resume(request: Request) -> JSONResponse:
    manager = _get_manager(request)
    return JSONResponse(manager.resume())


@router.post("/api/stop")
async def api_stop(request: Request) -> JSONResponse:
    manager = _get_manager(request)
    return JSONResponse(manager.stop())


@router.post("/api/hitl/{request_id}")
async def api_hitl_resolve(request: Request, request_id: str) -> JSONResponse:
    manager = _get_manager(request)
    body = await _read_json_body(request, allow_empty=True)
    action = str(body.get("action") or "retry").strip()
    resolved = manager.resolve_hitl(request_id, action)
    if not resolved:
        raise HTTPException(status_code=404, detail=f"No pending HITL request '{request_id}'")
    return JSONResponse({"ok": True, "request_id": request_id, "action": action})


@router.post("/api/mark-no-si/{doi:path}")
async def api_mark_no_si(request: Request, doi: str) -> JSONResponse:
    manager = _get_manager(request)
    try:
        res = manager.mark_no_si(doi)
        return JSONResponse(res)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/export")
async def api_export(request: Request) -> JSONResponse:
    manager = _get_manager(request)
    data = await _read_json_body(request, allow_empty=True)
    formats = data.get("formats") or ["zotero-rdf", "bib", "ris", "md", "json"]
    if isinstance(formats, str):
        formats = [f.strip() for f in formats.split(",") if f.strip()]
    try:
        res = await asyncio.to_thread(manager.export_project, data.get("project_dir"), formats)
        return JSONResponse(res)
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/config")
async def api_get_config(request: Request) -> JSONResponse:
    manager = _get_manager(request)
    return JSONResponse(manager.get_config_payload())


@router.put("/api/config")
async def api_put_config(request: Request) -> JSONResponse:
    manager = _get_manager(request)
    body = await _read_json_body(request, allow_empty=False)
    updates = body.get("config") if isinstance(body.get("config"), dict) else body
    updates = {k: v for k, v in updates.items() if k != "source_files"}
    try:
        res = manager.update_config(updates)
        return JSONResponse(res)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/doctor")
async def api_doctor(request: Request, offline: bool = Query(default=False)) -> JSONResponse:
    manager = _get_manager(request)
    manager.reload_config()
    diag = await asyncio.to_thread(run_doctor_checks, manager.cfg, check_apis=not offline)
    return JSONResponse(diag)


@router.post("/api/open-path")
async def api_open_path(request: Request) -> JSONResponse:
    body = await _read_json_body(request, allow_empty=False)
    raw_path = str(body.get("path") or "").strip()
    if not raw_path:
        raise HTTPException(status_code=400, detail="path is required")

    manager = _get_manager(request)
    allowed_roots: list[Path] = []
    if manager.active_project_dir is not None:
        allowed_roots.append(Path(manager.active_project_dir).expanduser().resolve())
    preview_proj = manager.preview_state.get("project_dir") if isinstance(manager.preview_state, dict) else None
    if preview_proj:
        p_root = Path(str(preview_proj)).expanduser().resolve()
        if p_root not in allowed_roots:
            allowed_roots.append(p_root)
    for known in getattr(manager, "known_project_dirs", []) or []:
        k_root = Path(known).expanduser().resolve()
        if k_root not in allowed_roots:
            allowed_roots.append(k_root)
    if not allowed_roots:
        allowed_roots.append(Path.cwd().resolve())

    candidate = Path(raw_path).expanduser()
    if ".." in candidate.parts:
        raise HTTPException(status_code=403, detail="Path traversal ('..') is not allowed")

    base = allowed_roots[0]
    target = (candidate if candidate.is_absolute() else (base / candidate)).resolve()

    if not any(target.is_relative_to(root) for root in allowed_roots):
        raise HTTPException(status_code=403, detail="Path escapes allowed project directory")

    if not target.exists():
        raise HTTPException(status_code=404, detail=f"Path does not exist: {target}")

    try:
        if sys.platform == "win32":
            os.startfile(str(target))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target)])
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to open path: {exc}") from exc

    return JSONResponse({"ok": True, "path": str(target)})


__all__ = ["router"]
