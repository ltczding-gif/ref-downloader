"""OA & Preprint browser fallback adapter: arXiv, bioRxiv/medRxiv, ChemRxiv, MDPI, Frontiers, PLOS, eLife, Beilstein, PMC."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from ref_downloader.browser.capture import try_direct_pdf
from ref_downloader.config import Config
from ref_downloader.publishers.generic import try_click_pdf
from ref_downloader.publishers.urls import beilstein_urls_from_doi, direct_pdf_url
from ref_downloader.state import STATUS_FAILED

PLATFORM_NAME = "oa_preprints"
OA_PREPRINT_PUBLISHERS: frozenset[str] = frozenset(
    {
        "arxiv",
        "biorxiv",
        "medrxiv",
        "chemrxiv",
        "mdpi",
        "frontiers",
        "plos",
        "elife",
        "beilstein",
        "pmc",
        "zenodo",
    }
)


async def try_oa_preprint_pdf(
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
    """Browser fallback for OA/preprint platforms (when OA fast-lane didn't already capture)."""
    stage = "main_pdf"
    pub = (publisher or "").lower()

    candidates: list[str] = []
    d_url = direct_pdf_url(doi, pub)
    if d_url:
        candidates.append(d_url)
    if pub == "beilstein":
        candidates.extend(beilstein_urls_from_doi(doi))

    for pdf_url in candidates:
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
    "OA_PREPRINT_PUBLISHERS",
    "PLATFORM_NAME",
    "try_oa_preprint_pdf",
]
