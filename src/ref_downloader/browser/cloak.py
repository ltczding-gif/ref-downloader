"""Optional CloakBrowser stealth Chromium adapter with graceful fallback."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from typing import Any, Optional

from ref_downloader.config import Config, resolve_cloak_profile_dir
from ref_downloader.network import build_chromium_proxy_bypass_list, build_no_proxy_env


def _ensure_cloak_pythonpath() -> None:
    cloak_pythonpath = os.environ.get("CLOAKBROWSER_PYTHONPATH", "").strip()
    if cloak_pythonpath and cloak_pythonpath not in sys.path:
        sys.path.insert(0, cloak_pythonpath)


def is_cloakbrowser_available() -> bool:
    """Return True if ``cloakbrowser`` can be imported in the current environment."""
    _ensure_cloak_pythonpath()
    return importlib.util.find_spec("cloakbrowser") is not None


def cloak_si_fast_human_config() -> dict[str, Any]:
    """Tuned human-like scroll config for fast SI link interaction in CloakBrowser."""
    return {
        "idle_between_actions": False,
        "scroll_delta_base": (260, 420),
        "scroll_pause_fast": (8, 25),
        "scroll_pause_slow": (25, 75),
        "scroll_accel_steps": (1, 1),
        "scroll_decel_steps": (1, 1),
        "scroll_settle_delay": (80, 180),
        "scroll_pre_move_delay": (20, 60),
    }


async def launch_cloak_context(
    cfg: Optional[Config] = None,
    *,
    headless: bool = False,
) -> Any:
    """Launch a persistent CloakBrowser context honoring config and Clash bypass rules."""
    _ensure_cloak_pythonpath()
    try:
        from cloakbrowser import launch_persistent_context_async  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "CloakBrowser requested but `cloakbrowser` is not installed. "
            "Install optional extra `pip install -e .[cloak]` or set browser.backend='edge'."
        ) from exc

    if cfg is not None:
        profile = resolve_cloak_profile_dir(cfg)
        humanize = cfg.browser.cloak_humanize
        human_preset = cfg.browser.cloak_human_preset
        proxy_raw = (cfg.browser.cloak_proxy or "").strip() or None
        geoip = bool(cfg.browser.cloak_geoip or (proxy_raw is not None))
    else:
        profile = Path.home() / ".local" / "cloakbrowser" / "profiles" / "ref-downloader"
        humanize = True
        human_preset = "default"
        proxy_raw = None
        geoip = False

    profile.mkdir(parents=True, exist_ok=True)
    launch_args = ["--disable-blink-features=AutomationControlled"]

    bypass_list = build_chromium_proxy_bypass_list(cfg)
    if bypass_list:
        launch_args.append(f"--proxy-bypass-list={bypass_list}")
        no_proxy = build_no_proxy_env(cfg)
        os.environ["NO_PROXY"] = no_proxy
        os.environ["no_proxy"] = no_proxy

    proxy_arg: Any = proxy_raw
    if proxy_raw and bypass_list:
        # CloakBrowser wraps Playwright; pass string or dict depending on cloakbrowser support.
        # Keep string proxy + --proxy-bypass-list arg so both CloakBrowser and Chromium honor bypass.
        proxy_arg = proxy_raw

    return await launch_persistent_context_async(
        profile,
        headless=headless,
        humanize=humanize,
        human_preset=human_preset,
        proxy=proxy_arg,
        geoip=geoip,
        args=launch_args,
        accept_downloads=True,
        viewport={"width": 1280, "height": 900},
    )


async def transfer_non_auth_cookies(
    src_ctx: Any,
    dst_ctx: Any,
    *,
    auth_hosts: Optional[list[str]] = None,
    domain_filter: Optional[str] = None,
) -> int:
    """Copy non-auth session cookies from *src_ctx* to *dst_ctx* during backend switch."""
    if src_ctx is None or dst_ctx is None:
        return 0
    blocked_hosts = {h.lower().lstrip(".") for h in (auth_hosts or []) if h}
    try:
        cookies = await src_ctx.cookies()
    except Exception:
        return 0

    to_copy: list[dict[str, Any]] = []
    for c in cookies or []:
        raw_domain = str(c.get("domain") or "")
        domain = raw_domain.lower().lstrip(".")
        if not domain:
            continue
        if any(domain == bh or domain.endswith(f".{bh}") for bh in blocked_hosts):
            continue
        if domain_filter and domain_filter.lower() not in domain:
            continue
        item = dict(c)
        name = str(item.get("name") or "")
        # Chromium CDP rejects __Host- cookies if `domain` is supplied instead of `url`
        if name.startswith("__Host-"):
            path = str(item.get("path") or "/")
            if not path.startswith("/"):
                path = "/" + path
            item.pop("domain", None)
            item.pop("path", None)
            item["url"] = f"https://{domain}{path}"
            item["secure"] = True
        to_copy.append(item)

    if not to_copy:
        return 0
    try:
        await dst_ctx.add_cookies(to_copy)
        return len(to_copy)
    except Exception:
        # Fallback per-cookie so one invalid cookie never drops the entire batch
        copied = 0
        for item in to_copy:
            try:
                await dst_ctx.add_cookies([item])
                copied += 1
            except Exception:
                continue
        return copied


__all__ = [
    "cloak_si_fast_human_config",
    "is_cloakbrowser_available",
    "launch_cloak_context",
    "transfer_non_auth_cookies",
]
