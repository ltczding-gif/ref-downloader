"""OJS & Chinese Academic Platform adapter: OJS, SciEngine (10.1360), Magtech (10.6023/10.3866), ECSJ, CSJ."""

from __future__ import annotations

import html as html_lib
import re
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urljoin

from ref_downloader.browser.barriers import ManualInterventionRequired, handle_access_barrier
from ref_downloader.browser.capture import NAV_TIMEOUT_MS, is_session_closed_error, try_direct_pdf
from ref_downloader.config import Config
from ref_downloader.publishers.generic import extract_meta_pdf_urls_from_html, try_click_pdf
from ref_downloader.publishers.urls import is_blocked_pdf_response_url, unique_preserve_order
from ref_downloader.state import STATUS_FAILED

PLATFORM_NAME = "ojs_cn"
OJS_CN_PUBLISHERS: frozenset[str] = frozenset({"ojs", "sciengine", "magtech", "ecsj", "csj"})


def extract_ojs_cn_pdf_urls_from_html(html: str, base_url: str = "") -> list[str]:
    """Extract PDF URLs from OJS / SciEngine / Magtech landing HTML."""
    found = extract_meta_pdf_urls_from_html(html, base_url=base_url)
    if not html:
        return found

    patterns = (
        r'href=["\']([^"\']*/article/download/[^"\']+)["\']',
        r'href=["\']([^"\']*attach_file[^"\']*\.pdf[^"\']*)["\']',
        r'href=["\']([^"\']*/doi/pdf/[^"\']+)["\']',
        r'href=["\']([^"\']*viewPDF[^"\']+)["\']',
    )
    for pat in patterns:
        for match in re.findall(pat, html, re.IGNORECASE):
            cleaned = html_lib.unescape(match).strip()
            if not cleaned:
                continue
            full = urljoin(base_url, cleaned) if base_url else cleaned
            if not is_blocked_pdf_response_url(full, "main_pdf") and full not in found:
                found.append(full)
    return unique_preserve_order(found)


async def try_ojs_cn_pdf(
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
    """Download articles hosted on OJS, SciEngine (10.1360), or Magtech (10.6023, 10.3866)."""
    stage = "main_pdf"
    pub = (publisher or "ojs").lower()
    landing = f"https://doi.org/{doi}"

    try:
        await page.goto(landing, wait_until="domcontentloaded", timeout=max(NAV_TIMEOUT_MS, 15_000))
        await page.wait_for_timeout(400)
        await handle_access_barrier(page, stage, auto_mode=auto_mode, cfg=cfg, event_bus=event_bus, ref=ref)
        html = await page.content()
        for candidate in extract_ojs_cn_pdf_urls_from_html(html, base_url=getattr(page, "url", landing)):
            attempt = await try_direct_pdf(
                page,
                ctx,
                candidate,
                dest,
                stage=stage,
                allow_navigation=True,
                close_other_pages=False,
                cfg=cfg,
                auto_mode=auto_mode,
                event_bus=event_bus,
                ref=ref,
            )
            if attempt["state"] != STATUS_FAILED:
                return attempt
    except ManualInterventionRequired:
        raise
    except Exception as exc:
        if is_session_closed_error(exc):
            raise

    cur_url = getattr(page, "url", "") or ""
    return await try_click_pdf(
        page,
        ctx,
        doi,
        pub,
        dest,
        stage=stage,
        use_current_page=(cur_url not in ("", "about:blank")),
        cfg=cfg,
        auto_mode=auto_mode,
        using_cloak=using_cloak,
        event_bus=event_bus,
        ref=ref,
    )


__all__ = [
    "OJS_CN_PUBLISHERS",
    "PLATFORM_NAME",
    "extract_ojs_cn_pdf_urls_from_html",
    "try_ojs_cn_pdf",
]
