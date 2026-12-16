"""IOPscience platform adapter: IOP Publishing, ECS, AAS."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from ref_downloader.browser.capture import try_direct_pdf
from ref_downloader.config import Config
from ref_downloader.publishers.generic import try_click_pdf
from ref_downloader.publishers.urls import direct_pdf_url
from ref_downloader.state import STATUS_FAILED

PLATFORM_NAME = "iop"
IOP_PUBLISHERS: frozenset[str] = frozenset({"iop", "ecs", "aas"})


async def try_iop_pdf(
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
    """Download IOPscience-hosted articles (IOP, ECS, AAS)."""
    stage = "main_pdf"
    pub = (publisher or "iop").lower()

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
    )


__all__ = [
    "IOP_PUBLISHERS",
    "PLATFORM_NAME",
    "try_iop_pdf",
]
