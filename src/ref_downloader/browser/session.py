"""Isolated Edge / CDP / CloakBrowser session management and lazy dual-backend routing."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any, Optional

from ref_downloader.browser.cloak import (
    is_cloakbrowser_available,
    launch_cloak_context,
    transfer_non_auth_cookies,
)
from ref_downloader.config import Config, resolve_edge_profile_dir
from ref_downloader.network import build_chromium_proxy_bypass_list, build_no_proxy_env

EDGE_TO_CLOAK_REASONS: frozenset[str] = frozenset(
    {
        "cloudflare_challenge_page",
        "radware_bot_manager",
        "request_rejected_page",
        "elsevier_pdf_security_verification",
    }
)

CLOAK_TO_EDGE_REASONS: frozenset[str] = frozenset(
    {
        "institutional_login_required",
        "institution_auth_redirect",
    }
)


def build_edge_launch_args(cfg: Optional[Config] = None) -> list[str]:
    """Build Chromium/Edge launch arguments honoring Clash bypass and extension settings."""
    args = [
        "--profile-directory=Default",
        "--disable-blink-features=AutomationControlled",
    ]
    if cfg is not None and cfg.browser.disable_extensions:
        args.append("--disable-extensions")

    bypass_list = build_chromium_proxy_bypass_list(cfg)
    if bypass_list:
        args.append(f"--proxy-bypass-list={bypass_list}")

    return args


def select_initial_backend(
    publisher: str,
    requested_backend: str = "auto",
    *,
    cloak_available: Optional[bool] = None,
) -> str:
    """Choose the initial browser backend for *publisher*."""
    mode = (requested_backend or "auto").strip().lower()
    if mode == "cloakbrowser":
        mode = "cloak"
    has_cloak = is_cloakbrowser_available() if cloak_available is None else cloak_available

    if mode == "edge":
        return "edge"
    if mode == "cloak":
        return "cloak" if has_cloak else "edge"

    # Auto routing: CCS uses CloakBrowser when available; institutional sites default to Edge.
    if (publisher or "").strip().lower() == "ccs" and has_cloak:
        return "cloak"
    return "edge"


def should_switch_backend(
    current_backend: str,
    reason: str,
    *,
    requested_backend: str = "auto",
    cloak_available: Optional[bool] = None,
) -> Optional[str]:
    """Return target backend (``'cloak'`` or ``'edge'``) when lazy fallback should occur."""
    mode = (requested_backend or "auto").strip().lower()
    if mode != "auto":
        return None

    has_cloak = is_cloakbrowser_available() if cloak_available is None else cloak_available
    cur = (current_backend or "edge").strip().lower()
    reason_l = (reason or "").strip().lower()

    if cur == "edge" and reason_l in EDGE_TO_CLOAK_REASONS and has_cloak:
        return "cloak"
    if cur == "cloak" and reason_l in CLOAK_TO_EDGE_REASONS:
        return "edge"
    return None


class BrowserSessionManager:
    """Manages lazy Edge, remote-CDP Edge, and optional CloakBrowser contexts."""

    def __init__(
        self,
        pw: Any,
        cfg: Config,
        *,
        requested_backend: Optional[str] = None,
        headless: bool = False,
        event_bus: Any = None,
    ) -> None:
        self.pw = pw
        self.cfg = cfg
        raw_backend = requested_backend or cfg.browser.backend or "auto"
        self.requested_backend = "cloak" if raw_backend == "cloakbrowser" else raw_backend
        self.headless = headless
        self.event_bus = event_bus
        self._contexts: dict[str, Any] = {}
        self._cdp_browsers: dict[str, Any] = {}

    def _emit(self, action: str, result: str, detail: str = "") -> None:
        if self.event_bus is not None:
            self.event_bus.emit("browser_session", action, result, detail=detail)

    def _apply_no_proxy_env(self) -> None:
        if self.cfg.network.bypass_clash_for_publishers:
            no_proxy = build_no_proxy_env(self.cfg)
            os.environ["NO_PROXY"] = no_proxy
            os.environ["no_proxy"] = no_proxy

    def edge_profile_dir(self) -> Path:
        return resolve_edge_profile_dir(self.cfg)

    def using_default_edge_profile(self) -> bool:
        return bool(self.cfg.browser.use_default_edge_profile and not (self.cfg.browser.edge_profile_dir or "").strip())

    def select_backend_for_publisher(self, publisher: str) -> str:
        chosen = select_initial_backend(publisher, self.requested_backend)
        if self.requested_backend == "cloak" and chosen == "edge":
            self._emit("select_backend", "fallback_to_edge", "cloakbrowser not installed")
        return chosen

    def should_switch(self, current_backend: str, reason: str) -> Optional[str]:
        return should_switch_backend(
            current_backend,
            reason,
            requested_backend=self.requested_backend,
        )

    async def get_context(self, backend: str = "edge") -> Any:
        key = "cloak" if backend == "cloak" else "edge"
        existing = self._contexts.get(key)
        if existing is not None:
            try:
                # Verify context is still alive
                _ = existing.pages
                return existing
            except Exception:
                self._contexts.pop(key, None)

        self._apply_no_proxy_env()

        if key == "cloak":
            ctx = await launch_cloak_context(self.cfg, headless=self.headless)
            self._contexts["cloak"] = ctx
            self._emit("launch", "cloak_ready", f"profile={self.cfg.browser.cloak_profile_dir or 'default'}")
            return ctx

        # Edge: either attach to remote CDP endpoint or launch isolated/configured persistent profile
        cdp_url = (self.cfg.browser.cdp_url or "").strip()
        if cdp_url:
            browser = await self.pw.chromium.connect_over_cdp(cdp_url)
            self._cdp_browsers["edge"] = browser
            contexts = list(getattr(browser, "contexts", []) or [])
            ctx = contexts[0] if contexts else await browser.new_context(accept_downloads=True)
            self._contexts["edge"] = ctx
            self._emit("attach_cdp", "edge_ready", cdp_url)
            return ctx

        profile_dir = self.edge_profile_dir()
        profile_dir.mkdir(parents=True, exist_ok=True)
        launch_args = build_edge_launch_args(self.cfg)
        try:
            ctx = await self.pw.chromium.launch_persistent_context(
                str(profile_dir),
                channel="msedge",
                headless=self.headless,
                accept_downloads=True,
                args=launch_args,
                viewport={"width": 1280, "height": 900},
            )
            self._contexts["edge"] = ctx
            self._emit(
                "launch",
                "edge_ready",
                f"profile={profile_dir} disable_extensions={self.cfg.browser.disable_extensions}",
            )
            return ctx
        except Exception as edge_exc:
            err_l = str(edge_exc).lower()
            missing_edge = any(
                tok in err_l
                for tok in (
                    "executable doesn't exist",
                    "not found",
                    "no such file",
                    "cannot find",
                    "distribution 'msedge'",
                    'distribution "msedge"',
                    "failed to launch",
                )
            )
            if not missing_edge or self.using_default_edge_profile():
                raise
            # Graceful cross-platform fallback to Playwright's bundled Chromium when Edge is unavailable
            chromium_profile = profile_dir.parent / "chromium-profile"
            chromium_profile.mkdir(parents=True, exist_ok=True)
            try:
                ctx = await self.pw.chromium.launch_persistent_context(
                    str(chromium_profile),
                    headless=self.headless,
                    accept_downloads=True,
                    args=launch_args,
                    viewport={"width": 1280, "height": 900},
                )
            except Exception as chromium_exc:
                raise RuntimeError(
                    "Could not launch Microsoft Edge or Playwright Chromium. "
                    "Install a browser with `playwright install msedge` or `playwright install chromium`."
                ) from chromium_exc
            self._contexts["edge"] = ctx
            self._emit(
                "launch",
                "chromium_fallback_ready",
                f"edge_unavailable_fallback profile={chromium_profile}",
            )
            return ctx

    async def switch_backend(
        self,
        from_backend: str,
        to_backend: str,
        *,
        domain_filter: Optional[str] = None,
    ) -> Any:
        src_ctx = self._contexts.get(from_backend)
        dst_ctx = await self.get_context(to_backend)
        if src_ctx is not None and dst_ctx is not None and src_ctx is not dst_ctx:
            copied = await transfer_non_auth_cookies(
                src_ctx,
                dst_ctx,
                auth_hosts=self.cfg.institution.auth_hosts,
                domain_filter=domain_filter,
            )
            self._emit("switch_backend", f"{from_backend}->{to_backend}", f"cookies_copied={copied}")
        return dst_ctx

    async def close_context(self, backend: str) -> None:
        key = "cloak" if backend == "cloak" else "edge"
        ctx = self._contexts.pop(key, None)
        cdp_browser = self._cdp_browsers.pop(key, None)
        if cdp_browser is not None:
            try:
                await cdp_browser.close()
            except Exception:
                pass
            return
        if ctx is not None:
            try:
                await ctx.close()
            except Exception:
                pass

    async def restart_context(self, backend: str, reason: str = "") -> Any:
        await self.close_context(backend)
        await asyncio.sleep(1.0)
        new_ctx = await self.get_context(backend)
        self._emit("restart", backend, reason[:120])
        return new_ctx

    async def close_all(self) -> None:
        for key in list(self._contexts.keys()):
            await self.close_context(key)


__all__ = [
    "BrowserSessionManager",
    "CLOAK_TO_EDGE_REASONS",
    "EDGE_TO_CLOAK_REASONS",
    "build_edge_launch_args",
    "select_initial_backend",
    "should_switch_backend",
]
