"""Atypon / Literatum platform adapter: Wiley, SAGE, Taylor & Francis, ACM, ASCE, CCS, Science, PNAS."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from ref_downloader.browser.barriers import ManualInterventionRequired, handle_access_barrier
from ref_downloader.browser.capture import (
    DL_TIMEOUT_MS,
    finalize_streamed_asset,
    make_attempt,
    save_asset_download,
    save_pdf_bytes_atomically,
    try_direct_pdf,
)
from ref_downloader.config import Config
from ref_downloader.publishers.generic import try_click_pdf
from ref_downloader.publishers.urls import (
    KNOWN_ASSET_EXTENSIONS,
    content_type_to_asset_ext,
    direct_pdf_url,
    host_matches_suffix,
    lower_unquoted,
    unique_preserve_order,
    url_asset_extension,
)
from ref_downloader.state import STATUS_DOWNLOADED, STATUS_FAILED, STATUS_MANUAL, part_path_for

PLATFORM_NAME = "atypon"
ATYPON_PUBLISHERS: frozenset[str] = frozenset(
    {"wiley", "sage", "tandfonline", "acm", "asce", "ccs", "science", "pnas"}
)


def same_wiley_host_family(candidate_host: str, resolved_host: str) -> bool:
    suffixes = (".onlinelibrary.wiley.com", ".wiley.com")
    return host_matches_suffix(candidate_host, suffixes) and host_matches_suffix(resolved_host, suffixes)


def filter_wiley_main_pdf_candidates(
    candidates: list[str],
    resolved_url: str,
    doi: str,
) -> tuple[list[str], list[dict[str, str]]]:
    """Filter Wiley candidates to legitimate same-family main-PDF routes matching *doi*."""
    resolved_host = (urlparse(resolved_url).netloc or "").lower()
    filtered: list[str] = []
    rejected: list[dict[str, str]] = []
    doi_token = lower_unquoted(doi)

    for href in candidates:
        parsed = urlparse(href)
        host = (parsed.netloc or "").lower()
        lowered = lower_unquoted(href)
        path = lower_unquoted(parsed.path)
        reason = ""

        masked_lowered = lowered.replace(doi_token, "") if doi_token else lowered
        if not same_wiley_host_family(host, resolved_host):
            reason = "external_host"
        elif any(tok in masked_lowered for tok in ("downloadsupplement", "pb-assets", "supporting-information", "supportinginformation")):
            reason = "supplementary_or_asset"
        elif any(tok in masked_lowered for tok in ("supplement", "suppl", "_si_")) or "/si/" in path:
            reason = "supplementary_or_asset"
        elif not any(tok in path for tok in ("/doi/pdf/", "/doi/epdf/", "pdfdirect")):
            reason = "not_main_pdf_route"
        elif doi_token and doi_token not in lowered:
            reason = "doi_mismatch"

        if reason:
            rejected.append({"url": href, "reason": reason})
            continue
        if href not in filtered:
            filtered.append(href)

    return filtered, rejected


def wiley_main_pdf_route_candidates(doi: str, resolved_url: str) -> list[str]:
    parsed = urlparse(resolved_url or "")
    bases: list[str] = []
    if same_wiley_host_family(parsed.netloc or "", parsed.netloc or ""):
        bases.append(f"{parsed.scheme or 'https'}://{parsed.netloc}")
    bases.append("https://onlinelibrary.wiley.com")

    routes: list[str] = []
    for base in unique_preserve_order(bases):
        routes.extend(
            [
                f"{base}/doi/pdfdirect/{doi}",
                f"{base}/doi/pdf/{doi}",
                f"{base}/doi/epdf/{doi}",
            ]
        )
    return unique_preserve_order(routes)


async def try_ccs_si_asset(
    page: Any,
    ctx: Any,
    doi: str,
    dest_base: Path,
    stage: str = "si",
    timeout: int = DL_TIMEOUT_MS,
    *,
    main_pdf_path: Optional[Path] = None,
    cfg: Optional[Config] = None,
    auto_mode: bool = False,
    event_bus: Any = None,
    ref: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """CCS Chemistry SI requires clicking /action/downloadSupplement from /doi/suppl/{doi}."""
    suppl_url = f"https://www.chinesechemsoc.org/doi/suppl/{doi}"
    try:
        await page.goto(suppl_url, wait_until="domcontentloaded", timeout=max(timeout, 45_000))
    except Exception:
        return make_attempt(STATUS_FAILED, "ccs_suppl_goto_failed")

    await page.wait_for_timeout(1000)
    try:
        await handle_access_barrier(page, stage, auto_mode=auto_mode, cfg=cfg, event_bus=event_bus, ref=ref)
    except ManualInterventionRequired as exc:
        return make_attempt(STATUS_MANUAL, exc.reason, auto_retry_page=page if auto_mode else None)

    try:
        href = await page.evaluate(
            """() => {
                const a = Array.from(document.querySelectorAll('a[href]'))
                    .find((node) => (node.href || '').includes('/action/downloadSupplement'));
                return a ? a.href : null;
            }"""
        )
    except Exception:
        return make_attempt(STATUS_FAILED, "ccs_suppl_link_eval_failed")

    if not href:
        return make_attempt(STATUS_FAILED, "ccs_suppl_link_missing")

    ext = url_asset_extension(href) or ".bin"
    dest = dest_base.with_name(f"{dest_base.name}{ext}")
    dl_obj = None

    def on_download(dl: Any) -> None:
        nonlocal dl_obj
        if dl_obj is None:
            dl_obj = dl

    page.on("download", on_download)
    try:
        clicked = await page.evaluate(
            """(href) => {
                const anchors = Array.from(document.querySelectorAll('a[href]'));
                const a = anchors.find((node) => (node.href || '') === href)
                    || anchors.find((node) => (node.href || '').includes('/action/downloadSupplement'));
                if (!a) return false;
                a.scrollIntoView({block: 'center', inline: 'nearest'});
                a.click();
                return true;
            }""",
            href,
        )
        if not clicked:
            return make_attempt(STATUS_FAILED, "ccs_suppl_click_failed")

        for _ in range(max(20, timeout // 200)):
            if dl_obj:
                break
            await page.wait_for_timeout(200)

        if dl_obj:
            saved = await save_asset_download(dl_obj, dest, stage, ext, institution_cfg=cfg)
            if saved["state"] == STATUS_DOWNLOADED:
                return saved

        try:
            resp = await ctx.request.get(
                href,
                timeout=timeout,
                max_redirects=5,
                headers={"Referer": suppl_url},
            )
            if resp.ok:
                inferred_ext = content_type_to_asset_ext(resp.headers.get("content-type", ""))
                if inferred_ext and (ext == ".bin" or ext not in KNOWN_ASSET_EXTENSIONS):
                    ext = inferred_ext
                    dest = dest_base.with_name(f"{dest_base.name}{ext}")
                body = await resp.body()
                if body:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    part = part_path_for(dest)
                    part.write_bytes(body)
                    saved = finalize_streamed_asset(
                        part,
                        dest,
                        ext,
                        stage=stage,
                        main_pdf_path=main_pdf_path,
                        institution_cfg=cfg,
                    )
                    if saved["state"] == STATUS_DOWNLOADED:
                        saved.setdefault("asset_ext", ext)
                        saved.setdefault("asset_path", str(dest))
                        saved.setdefault("path", str(dest))
                        return saved
        except Exception:
            pass
    finally:
        try:
            page.remove_listener("download", on_download)
        except Exception:
            pass

    return make_attempt(STATUS_FAILED, "ccs_suppl_asset_fetch_failed")


async def try_atypon_pdf(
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
    """Download Atypon/Literatum articles (Wiley, SAGE, T&F, ACM, ASCE, CCS, Science, PNAS)."""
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

    def _wiley_filter(raw_candidates: list[str], resolved_url: str, target_doi: str) -> tuple[list[str], list[dict[str, str]]]:
        filtered, rejected = filter_wiley_main_pdf_candidates(raw_candidates, resolved_url, target_doi)
        routes = wiley_main_pdf_route_candidates(target_doi, resolved_url)
        route_filtered, route_rejected = filter_wiley_main_pdf_candidates(routes, resolved_url, target_doi)
        merged = unique_preserve_order(route_filtered + filtered)
        return merged, rejected + route_rejected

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
        candidate_filter=_wiley_filter if pub == "wiley" else None,
        page_context_fetch_only=(pub == "wiley"),
    )


__all__ = [
    "ATYPON_PUBLISHERS",
    "PLATFORM_NAME",
    "filter_wiley_main_pdf_candidates",
    "same_wiley_host_family",
    "try_atypon_pdf",
    "try_ccs_si_asset",
    "wiley_main_pdf_route_candidates",
]
