"""Generic Meta / Longtail platform adapter: RSC, CUP, De Gruyter, World Scientific, KPS, Annual Reviews, APS, Royal Society."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from ref_downloader.browser.capture import make_attempt, try_direct_pdf
from ref_downloader.config import Config
from ref_downloader.publishers.generic import try_click_pdf
from ref_downloader.publishers.urls import (
    aps_pdf_url_from_doi,
    aps_si_urls_from_doi,
    direct_pdf_url,
    rsc_articlepdf_url_from_landing,
)
from ref_downloader.state import STATUS_FAILED

PLATFORM_NAME = "longtail"
LONGTAIL_PUBLISHERS: frozenset[str] = frozenset(
    {
        "rsc",
        "cup",
        "degruyter",
        "worldscientific",
        "kps",
        "annualreviews",
        "aps",
        "royalsociety",
    }
)


async def try_longtail_pdf(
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
    """Download longtail publisher articles (RSC, CUP, De Gruyter, World Scientific, KPS, Annual Reviews, APS)."""
    stage = "main_pdf"
    pub = (publisher or "").lower()

    pdf_url = aps_pdf_url_from_doi(doi) if pub == "aps" else direct_pdf_url(doi, pub)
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

    async def _post_landing_hook(p: Any) -> Optional[dict[str, Any]]:
        if pub == "rsc":
            rsc_pdf = rsc_articlepdf_url_from_landing(getattr(p, "url", ""))
            if rsc_pdf:
                rsc_attempt = await try_direct_pdf(
                    p,
                    ctx,
                    rsc_pdf,
                    dest,
                    stage=stage,
                    allow_navigation=False,
                    cfg=cfg,
                    auto_mode=auto_mode,
                    event_bus=event_bus,
                    ref=ref,
                )
                if rsc_attempt["state"] != STATUS_FAILED:
                    return rsc_attempt
        if pub == "aps":
            aps_pdf = aps_pdf_url_from_doi(doi)
            if aps_pdf:
                aps_attempt = await try_direct_pdf(
                    p,
                    ctx,
                    aps_pdf,
                    dest,
                    stage=stage,
                    allow_navigation=True,
                    close_other_pages=False,
                    cfg=cfg,
                    auto_mode=auto_mode,
                    event_bus=event_bus,
                    ref=ref,
                )
                if aps_attempt["state"] != STATUS_FAILED:
                    return aps_attempt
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
        pre_click_hook=_post_landing_hook if pub in ("rsc", "aps") else None,
    )


def longtail_extra_si_urls(doi: str, publisher: str) -> list[str]:
    # APS papers with SI expose /supplemental/ anchors directly in the DOM;
    # unconditionally injecting guessed /supplemental/{doi} URLs causes false
    # failures on no-SI APS papers.
    return []


__all__ = [
    "LONGTAIL_PUBLISHERS",
    "PLATFORM_NAME",
    "longtail_extra_si_urls",
    "try_longtail_pdf",
]
