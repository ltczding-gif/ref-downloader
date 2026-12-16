"""Silverchair platform adapter: ACS (2026), OUP, AIP, AVS, SPIE, ASME, Optica."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from ref_downloader.browser.capture import NAV_TIMEOUT_MS, make_attempt, try_direct_pdf
from ref_downloader.config import Config
from ref_downloader.publishers.generic import try_click_pdf
from ref_downloader.publishers.urls import direct_pdf_url
from ref_downloader.state import STATUS_FAILED

PLATFORM_NAME = "silverchair"
SILVERCHAIR_PUBLISHERS: frozenset[str] = frozenset(
    {"acs", "oup", "aip", "avs", "spie", "asme", "osa", "optica"}
)


async def wait_for_aip_loading_page(page: Any, stage: str = "main_pdf") -> None:
    """Wait for AIP/AVS ``请稍候…`` (Please wait) loading shell to transition to the article."""
    try:
        title = (await page.title()).strip()
        if "稍候" in title or "稍后" in title or title in ("", "Loading..."):
            await page.wait_for_function(
                "() => !document.title.includes('稍候') && !document.title.includes('稍后') && document.title.length > 2",
                timeout=20_000,
            )
            await page.wait_for_timeout(250)
    except Exception:
        pass


async def try_silverchair_pdf(
    page: Any,
    ctx: Any,
    doi: str,
    publisher: str,
    dest: Path,
    *,
    cfg: Optional[Config] = None,
    auto_mode: bool = False,
    using_cloak: bool = False,
    event_bus: Any = None,
    ref: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Download Silverchair-hosted articles (ACS 2026, OUP, AIP, AVS, SPIE, ASME, Optica)."""
    stage = "main_pdf"
    pub = (publisher or "").lower()

    pdf_url = direct_pdf_url(doi, pub)
    if pdf_url:
        attempt = await try_direct_pdf(
            page,
            ctx,
            pdf_url,
            dest,
            stage=stage,
            allow_navigation=True,
            cfg=cfg,
            auto_mode=auto_mode,
            event_bus=event_bus,
            ref=ref,
        )
        if attempt["state"] != STATUS_FAILED:
            return attempt

    async def _aip_hook(p: Any) -> Optional[dict[str, Any]]:
        if pub in ("aip", "avs"):
            await wait_for_aip_loading_page(p, stage=stage)
        return None

    return await try_click_pdf(
        page,
        ctx,
        doi,
        pub,
        dest,
        stage=stage,
        cfg=cfg,
        auto_mode=auto_mode,
        using_cloak=using_cloak,
        event_bus=event_bus,
        ref=ref,
        pre_click_hook=_aip_hook if pub in ("aip", "avs") else None,
    )


__all__ = [
    "PLATFORM_NAME",
    "SILVERCHAIR_PUBLISHERS",
    "try_silverchair_pdf",
    "wait_for_aip_loading_page",
]
