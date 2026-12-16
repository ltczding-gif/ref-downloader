"""IEEE Xplore platform adapter with stamp.jsp -> stampPDF/getPDF.jsp iframe extraction."""

from __future__ import annotations

import html as html_lib
import re
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from ref_downloader.browser.capture import (
    DL_TIMEOUT_MS,
    NAV_TIMEOUT_MS,
    fetch_pdf_from_viewer,
    make_attempt,
    try_direct_pdf,
)
from ref_downloader.config import Config
from ref_downloader.publishers.generic import try_click_pdf
from ref_downloader.publishers.urls import (
    ieee_arnumber_from_url,
    ieee_getpdf_url_from_arnumber,
    ieee_stamp_url_from_page_url,
    unique_preserve_order,
)
from ref_downloader.state import STATUS_DOWNLOADED, STATUS_FAILED

PLATFORM_NAME = "ieee"


def extract_ieee_iframe_pdf_url_from_html(html: str, base_url: str = "https://ieeexplore.ieee.org/") -> Optional[str]:
    """Extract the real ``stampPDF/getPDF.jsp`` PDF URL from an IEEE ``stamp.jsp`` wrapper HTML."""
    if not html:
        return None
    soup = BeautifulSoup(html, "lxml")

    for tag_name, attr in (("iframe", "src"), ("embed", "src"), ("object", "data")):
        for node in soup.find_all(tag_name):
            raw = str(node.get(attr) or "").strip()
            if not raw:
                continue
            decoded = html_lib.unescape(raw)
            if "getpdf.jsp" in decoded.lower() or "stamppdf/" in decoded.lower() or decoded.lower().endswith(".pdf"):
                return urljoin(base_url, decoded)

    # Regex fallback for script-injected iframe src strings
    match = re.search(
        r"""(["'])((?:https?:)?//[^"']*stampPDF/getPDF\.jsp[^"']*|/stampPDF/getPDF\.jsp[^"']*)\1""",
        html,
        re.IGNORECASE,
    )
    if match:
        return urljoin(base_url, html_lib.unescape(match.group(2)))

    return None


async def extract_ieee_iframe_pdf_url(page: Any) -> Optional[str]:
    """Inspect a live IEEE stamp.jsp page for its ``stampPDF/getPDF.jsp`` iframe PDF URL."""
    base_url = getattr(page, "url", "") or "https://ieeexplore.ieee.org/"
    try:
        srcs = await page.evaluate(
            """() => Array.from(document.querySelectorAll('iframe[src], embed[src], object[data]'))
                .map(n => n.src || n.data || '')
                .filter(Boolean)"""
        )
        if isinstance(srcs, list):
            for src in srcs:
                if isinstance(src, str) and (
                    "getpdf.jsp" in src.lower() or "stamppdf/" in src.lower() or src.lower().endswith(".pdf")
                ):
                    return urljoin(base_url, src)
    except Exception:
        pass

    try:
        html = await page.content()
        found = extract_ieee_iframe_pdf_url_from_html(html, base_url=base_url)
        if found:
            return found
    except Exception:
        pass

    arnumber = ieee_arnumber_from_url(base_url)
    if arnumber:
        return ieee_getpdf_url_from_arnumber(arnumber)
    return None


async def try_ieee_pdf(
    page: Any,
    ctx: Any,
    doi: str,
    dest: Path,
    *,
    cfg: Optional[Config] = None,
    auto_mode: bool = False,
    using_cloak: bool = False,
    event_bus: Any = None,
    ref: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Download IEEE Xplore article via doi.org -> stamp.jsp -> stampPDF/getPDF.jsp iframe."""
    stage = "main_pdf"
    landing_url = f"https://doi.org/{doi}"
    try:
        await page.goto(landing_url, wait_until="domcontentloaded", timeout=max(NAV_TIMEOUT_MS, 15_000))
    except Exception:
        pass

    stamp_url = ieee_stamp_url_from_page_url(getattr(page, "url", "") or "")
    candidate_urls: list[str] = []
    if stamp_url:
        try:
            await page.goto(stamp_url, wait_until="domcontentloaded", timeout=max(DL_TIMEOUT_MS, 15_000))
            await page.wait_for_timeout(500)
        except Exception:
            pass
        iframe_pdf = await extract_ieee_iframe_pdf_url(page)
        if iframe_pdf:
            candidate_urls.append(iframe_pdf)
        candidate_urls.append(stamp_url)

    arnumber = ieee_arnumber_from_url(getattr(page, "url", "") or "")
    if arnumber:
        getpdf = ieee_getpdf_url_from_arnumber(arnumber)
        if getpdf:
            candidate_urls.append(getpdf)

    for pdf_url in unique_preserve_order(candidate_urls):
        attempt = await try_direct_pdf(
            page,
            ctx,
            pdf_url,
            dest,
            stage=stage,
            allow_navigation=True,
            close_other_pages=False,
            cfg=cfg,
            auto_mode=auto_mode,
            event_bus=event_bus,
            ref=ref,
        )
        if attempt["state"] == STATUS_DOWNLOADED:
            return attempt

    viewer_attempt = await fetch_pdf_from_viewer(
        page,
        ctx,
        dest,
        stage,
        cfg=cfg,
        event_bus=event_bus,
        ref=ref,
    )
    if viewer_attempt["state"] == STATUS_DOWNLOADED:
        return viewer_attempt

    return await try_click_pdf(
        page,
        ctx,
        doi,
        "ieee",
        dest,
        stage=stage,
        use_current_page=bool(stamp_url),
        cfg=cfg,
        auto_mode=auto_mode,
        using_cloak=using_cloak,
        event_bus=event_bus,
        ref=ref,
    )


__all__ = [
    "PLATFORM_NAME",
    "extract_ieee_iframe_pdf_url",
    "extract_ieee_iframe_pdf_url_from_html",
    "try_ieee_pdf",
]
