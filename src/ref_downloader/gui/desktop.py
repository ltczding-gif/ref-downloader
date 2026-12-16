"""pywebview desktop launcher with dedicated ProactorEventLoop daemon thread."""

from __future__ import annotations

import asyncio
import os
import socket
import sys
import threading
from pathlib import Path
from typing import Any, Optional

import uvicorn
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ref_downloader import __version__
from ref_downloader.gui.app import create_app


def resolve_webview2_storage_dir() -> Path:
    """Return isolated WebView2 storage path (never colliding with Edge profile)."""
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local_app) / "ref-downloader" / "webview2"
    return Path.home() / ".local" / "share" / "ref-downloader" / "webview2"


class PyWebviewAPI:
    """JS bridge exposed at ``window.pywebview.api`` for native file/folder pickers."""

    def __init__(self) -> None:
        self._window: Any = None

    def attach_window(self, window: Any) -> None:
        self._window = window

    def pick_file(self, title: str = "Select file", file_types: Optional[list[str]] = None) -> Optional[str]:
        if self._window is None:
            return None
        import webview

        ft = tuple(file_types) if file_types else (
            "Supported Files (*.pdf;*.bib;*.ris;*.txt;*.csv;*.sqlite)",
            "All Files (*.*)",
        )
        file_dialog_enum = getattr(webview, "FileDialog", None)
        open_mode = getattr(file_dialog_enum, "OPEN", None) if file_dialog_enum is not None else None
        if open_mode is None:
            open_mode = webview.OPEN_DIALOG
        res = self._window.create_file_dialog(
            open_mode,
            allow_multiple=False,
            file_types=ft,
        )
        if res and isinstance(res, (list, tuple)):
            return str(res[0])
        return None

    def pick_folder(self, title: str = "Select folder") -> Optional[str]:
        if self._window is None:
            return None
        import webview

        file_dialog_enum = getattr(webview, "FileDialog", None)
        folder_mode = getattr(file_dialog_enum, "FOLDER", None) if file_dialog_enum is not None else None
        if folder_mode is None:
            folder_mode = webview.FOLDER_DIALOG
        res = self._window.create_file_dialog(folder_mode)
        if res and isinstance(res, (list, tuple)):
            return str(res[0])
        return None


class _ReadySignalingServer(uvicorn.Server):
    """Uvicorn server subclass that signals a threading.Event once socket & lifespan are ready."""

    def __init__(self, config: uvicorn.Config, ready_event: threading.Event) -> None:
        super().__init__(config)
        self._ready_event = ready_event

    async def startup(self, sockets: Optional[list[socket.socket]] = None) -> None:
        await super().startup(sockets=sockets)
        self._ready_event.set()


def _bind_tcp_socket(host: str, port: int) -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, int(port)))
    sock.listen(128)
    sock.setblocking(False)
    bound_port = int(sock.getsockname()[1])
    return sock, bound_port


def launch_gui(
    host: str = "127.0.0.1",
    port: int = 0,
    headless_server: bool = False,
    config_path: Optional[Path] = None,
) -> None:
    """Launch FastAPI + SSE server and (unless *headless_server*) the isolated pywebview window."""
    app = create_app(config_path=config_path)
    if host in {"127.0.0.1", "localhost"}:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    sock, bound_port = _bind_tcp_socket(host, port)

    if headless_server:
        if sys.platform == "win32":
            try:
                asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
            except Exception:
                pass
        loop = asyncio.ProactorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        config = uvicorn.Config(app, host=host, port=bound_port, log_level="info")
        server = uvicorn.Server(config)
        print(f"RefDownloader GUI headless server listening on http://{host}:{bound_port}/", flush=True)
        try:
            loop.run_until_complete(server.serve(sockets=[sock]))
        finally:
            try:
                sock.close()
            except OSError:
                pass
            loop.close()
        return

    try:
        import webview  # type: ignore[import-not-found]
    except ImportError as exc:
        try:
            sock.close()
        except OSError:
            pass
        raise RuntimeError(
            "pywebview is not installed. Install GUI dependencies with "
            "`pip install -e \".[gui]\"` or run with `--headless-server`."
        ) from exc

    ready_event = threading.Event()
    server_holder: dict[str, Any] = {}

    def _server_thread() -> None:
        loop = asyncio.ProactorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        config = uvicorn.Config(
            app,
            host=host,
            port=bound_port,
            log_level="warning",
            timeout_graceful_shutdown=3,
        )
        server = _ReadySignalingServer(config, ready_event)
        server_holder["server"] = server
        server_holder["loop"] = loop
        try:
            loop.run_until_complete(server.serve(sockets=[sock]))
        finally:
            ready_event.set()
            try:
                sock.close()
            except OSError:
                pass
            loop.close()

    thread = threading.Thread(target=_server_thread, name="refdl-gui-server", daemon=True)
    thread.start()

    if not ready_event.wait(timeout=15.0):
        raise RuntimeError("Timed out waiting for local GUI server startup")

    api = PyWebviewAPI()
    window = webview.create_window(
        f"RefDownloader v{__version__}",
        f"http://{host}:{bound_port}/",
        js_api=api,
        width=1280,
        height=840,
        min_size=(980, 680),
    )
    api.attach_window(window)

    def _request_shutdown() -> None:
        mgr = getattr(app.state, "session_manager", None)
        lp = server_holder.get("loop")
        if mgr is not None and lp is not None and not lp.is_closed():
            try:
                lp.call_soon_threadsafe(mgr.stop)
                lp.call_soon_threadsafe(mgr.event_bus.emit, "run", "server_closing", "closing")
            except RuntimeError:
                pass
        srv = server_holder.get("server")
        if srv is not None:
            srv.should_exit = True

    events_obj = getattr(window, "events", None)
    closing_evt = getattr(events_obj, "closing", None)
    if closing_evt is not None:
        try:
            closing_evt += _request_shutdown
        except Exception:
            pass

    storage_dir = resolve_webview2_storage_dir()
    storage_dir.mkdir(parents=True, exist_ok=True)
    try:
        webview.start(
            gui="edgechromium" if sys.platform == "win32" else None,
            storage_path=str(storage_dir),
            private_mode=False,
        )
    finally:
        _request_shutdown()
        thread.join(timeout=6.0)


__all__ = [
    "PyWebviewAPI",
    "launch_gui",
    "resolve_webview2_storage_dir",
]
