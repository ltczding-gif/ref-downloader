"""ScienceDirect / Cell Press / Lancet / KeAi platform adapter."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

from ref_downloader.browser.barriers import (
    ManualInterventionRequired,
    handle_access_barrier,
    inspect_access_barrier,
)
from ref_downloader.browser.capture import (
    DL_TIMEOUT_MS,
    NAV_TIMEOUT_MS,
    RESPONSE_BODY_TIMEOUT_MS,
    close_page_quietly,
    inspect_pdf_surface,
    is_session_closed_error,
    make_attempt,
    save_asset_download,
    try_direct_pdf,
)
from ref_downloader.config import Config
from ref_downloader.network import make_async_httpx_client
from ref_downloader.publishers.generic import (
    collect_anchor_records,
    expand_si_disclosures,
    extract_si_links_from_html,
    is_probable_si_anchor,
    si_link_score,
    try_click_pdf,
)
from ref_downloader.publishers.urls import (
    PDF_SELECTORS,
    SI_WAIT_BUDGET_MS,
    cell_showpdf_url_from_pii,
    is_probable_pdf_source_url,
    lower_unquoted,
    normalize_si_link,
    unique_preserve_order,
    url_asset_extension,
)
from ref_downloader.state import STATUS_DOWNLOADED, STATUS_FAILED, STATUS_MANUAL

PLATFORM_NAME = "elsevier"

# P1 FIX: 15,000ms exceeds the 10,000ms retry_click_10s threshold so the re-click actually fires.
ELSEVIER_POPUP_POLL_MS = int(os.environ.get("REF_DOWNLOADER_ELSEVIER_POPUP_POLL_MS", "15000"))
ELSEVIER_POPUP_SETTLE_MS = 20_000
ELSEVIER_POPUP_CAPTURE_WAIT_MS = 8_000
ELSEVIER_PRE_CLICK_MIN_WAIT_MS = 8_000
ELSEVIER_PRE_CLICK_MAX_WAIT_MS = 10_000
ELSEVIER_SI_DOWNLOAD_ALL_TIMEOUT_MS = 25_000

# P1 FIX: Probe .pdf BEFORE .mp4!
ELSEVIER_SI_CANDIDATE_EXTENSIONS: tuple[str, ...] = (
    "pdf",
    "docx",
    "doc",
    "xlsx",
    "xls",
    "zip",
    "csv",
    "mp4",
)
ELSEVIER_SI_NO_EVIDENCE_PROBE_EXTENSIONS: tuple[str, ...] = (
    "pdf",
    "docx",
    "zip",
    "mp4",
)
ELSEVIER_SI_MAX_MMC = int(os.environ.get("REF_DOWNLOADER_ELSEVIER_SI_MAX_MMC", "5"))
ELSEVIER_SI_CANDIDATE_LIMIT = int(os.environ.get("REF_DOWNLOADER_ELSEVIER_SI_CANDIDATE_LIMIT", "50"))
ELSEVIER_SI_PROBE_TIMEOUT_MS = 5_000

ELSEVIER_TRANSIENT_POPUP_REASONS: frozenset[str] = frozenset(
    {
        "elsevier_crasolve_shell",
        "elsevier_pdf_security_verification",
        "elsevier_popup_not_captured",
        "auto_retry_no_pdf",
    }
)

_DOWNLOAD_ALL_ALLOW_TOKENS: tuple[str, ...] = (
    "supplementary",
    "supporting",
    "download all files",
)
_DOWNLOAD_ALL_REJECT_TOKENS: tuple[str, ...] = (
    "image",
    "figure",
    "table",
    "chart",
    "graph",
    "slide",
    "ppt",
)


def is_valid_elsevier_si_download_all_button(text: str) -> bool:
    """P1 FIX: Strict button text whitelist preventing clicks on 'Download all images' etc."""
    norm = re.sub(r"\s+", " ", (text or "")).strip().lower()
    if not norm:
        return False
    if any(bad in norm for bad in _DOWNLOAD_ALL_REJECT_TOKENS):
        return False
    return any(good in norm for good in _DOWNLOAD_ALL_ALLOW_TOKENS)


def select_elsevier_si_download_all_button_index(button_texts: list[str]) -> Optional[int]:
    """Select the index of a valid supplementary download-all button, or None."""
    for idx, text in enumerate(button_texts):
        if is_valid_elsevier_si_download_all_button(text):
            return idx
    return None


def is_elsevier_article_surface(url: str) -> bool:
    lowered = lower_unquoted(url or "")
    return (
        "sciencedirect.com/science/article" in lowered
        or "linkinghub.elsevier.com/retrieve/pii" in lowered
        or "cell.com/" in lowered
        or "thelancet.com/" in lowered
    )


def extract_elsevier_pii(url: str) -> Optional[str]:
    match = re.search(r"/pii/([A-Za-z0-9()\-]+)", url or "")
    if match:
        return match.group(1)
    match_fulltext = re.search(r"/fulltext/(S[0-9X()\-]+)", url or "", re.IGNORECASE)
    if match_fulltext:
        return match_fulltext.group(1)
    return None


def extract_elsevier_pii_from_blob(text: str) -> Optional[str]:
    blob = text or ""
    for pattern in (
        r"PII[:/\s]+([A-Za-z0-9()\-]+)",
        r"1-s2\.0-([A-Za-z0-9()\-]+)",
        r"/pii/([A-Za-z0-9()\-]+)",
    ):
        match = re.search(pattern, blob)
        if match:
            return re.sub(r"[^A-Za-z0-9]", "", match.group(1))
    return None


def extract_elsevier_pii_from_crossref_message(message: dict[str, Any]) -> Optional[str]:
    blobs: list[str] = []
    for key in ("URL", "resource", "article-number"):
        value = message.get(key)
        if isinstance(value, str):
            blobs.append(value)
        elif isinstance(value, dict):
            blobs.append(json.dumps(value, ensure_ascii=False))
    for link in message.get("link", []) or []:
        if isinstance(link, dict):
            blobs.append(json.dumps(link, ensure_ascii=False))
    return extract_elsevier_pii_from_blob("\n".join(blobs))


async def elsevier_pii_from_crossref(page: Any, doi: str) -> Optional[str]:
    clean_doi = (doi or "").strip()
    if not clean_doi or page is None:
        return None
    url = f"https://api.crossref.org/works/{quote(clean_doi, safe='')}"
    try:
        resp = await page.context.request.get(
            url,
            timeout=min(RESPONSE_BODY_TIMEOUT_MS, 10_000),
            headers={"Accept": "application/json"},
        )
        if not resp.ok:
            return None
        data = await resp.json()
        message = data.get("message", {}) if isinstance(data, dict) else {}
        return extract_elsevier_pii_from_crossref_message(message)
    except Exception:
        return None


def elsevier_article_url_from_pii(pii: str) -> str:
    clean_pii = re.sub(r"[^A-Za-z0-9]", "", pii or "")
    return f"https://www.sciencedirect.com/science/article/pii/{clean_pii}"


def elsevier_pdfft_url_from_pii(pii: str) -> str:
    return f"{elsevier_article_url_from_pii(pii)}/pdfft?isDTMRedir=true&download=true"


def elsevier_si_candidate_urls_from_pii(pii: str, max_mmc: int = ELSEVIER_SI_MAX_MMC) -> list[str]:
    clean_pii = re.sub(r"[^A-Za-z0-9]", "", pii or "")
    if not clean_pii:
        return []
    urls: list[str] = []
    for idx in range(1, max_mmc + 1):
        for ext in ELSEVIER_SI_CANDIDATE_EXTENSIONS:
            urls.append(f"https://ars.els-cdn.com/content/image/1-s2.0-{clean_pii}-mmc{idx}.{ext}")
    return urls


def elsevier_has_si_text_evidence(html: str, anchors: list[dict[str, str]]) -> bool:
    html_lower = lower_unquoted(html or "")
    anchor_text = " ".join((item.get("text") or "") for item in anchors).lower()
    evidence_tokens = (
        "appendix a. supplementary data",
        "supplementary data",
        "supplementary material",
        "supplementary file",
        "supplementary files",
        "download all supplementary",
        "download supplementary",
        "extras (",
    )
    return any(token in html_lower or token in anchor_text for token in evidence_tokens)


async def probe_elsevier_si_asset_urls(
    ctx: Any,
    pii: str,
    *,
    has_text_evidence: bool,
    cfg: Optional[Config] = None,
) -> list[str]:
    clean_pii = re.sub(r"[^A-Za-z0-9]", "", pii or "")
    if not clean_pii:
        return []

    max_mmc = ELSEVIER_SI_MAX_MMC if has_text_evidence else 1
    extensions = (
        ELSEVIER_SI_CANDIDATE_EXTENSIONS
        if has_text_evidence
        else ELSEVIER_SI_NO_EVIDENCE_PROBE_EXTENSIONS
    )
    found: list[str] = []
    for idx in range(1, max_mmc + 1):
        for ext in extensions:
            url = f"https://ars.els-cdn.com/content/image/1-s2.0-{clean_pii}-mmc{idx}.{ext}"
            ok = False
            if ctx is not None:
                try:
                    resp = await ctx.request.head(url, timeout=ELSEVIER_SI_PROBE_TIMEOUT_MS, max_redirects=2)
                    if resp.ok:
                        ok = True
                except Exception:
                    ok = False
            if not ok:
                try:
                    async with make_async_httpx_client(
                        url,
                        cfg,
                        bypass=True,
                        timeout=ELSEVIER_SI_PROBE_TIMEOUT_MS / 1000.0,
                    ) as client:
                        hresp = await client.head(
                            url,
                            headers={"Referer": "https://www.sciencedirect.com/"},
                        )
                        if 200 <= hresp.status_code < 400:
                            ok = True
                except Exception:
                    pass
            if ok:
                found.append(url)
        if found and not has_text_evidence:
            break
    return found


async def get_elsevier_si_links(
    page: Any,
    doi: str = "",
    ctx: Any = None,
    *,
    cfg: Optional[Config] = None,
    max_links: int = ELSEVIER_SI_CANDIDATE_LIMIT,
) -> list[str]:
    """P1 FIX: DOM-first SI discovery, falling back to PII probing (.pdf before .mp4) only if empty."""
    base_url = getattr(page, "url", "") or ""
    budget_ms = SI_WAIT_BUDGET_MS.get("elsevier", 5500)
    deadline = time.monotonic() + (budget_ms / 1000.0)
    html = ""
    anchors: list[dict[str, str]] = []

    try:
        await page.wait_for_load_state("load", timeout=min(8_000, NAV_TIMEOUT_MS + 3_000))
    except Exception:
        pass

    # 1. DOM-first inspection (expand collapsed supplementary sections if first pass is empty)
    expanded_once = False
    while True:
        try:
            base_url = page.url or base_url
            html = await page.content()
        except Exception:
            if time.monotonic() >= deadline:
                break
            await page.wait_for_timeout(400)
            continue

        anchors = await collect_anchor_records(page)
        scored: list[tuple[int, str]] = []
        seen: set[str] = set()

        for link in extract_si_links_from_html(html, base_url, "elsevier"):
            score = si_link_score(link, "elsevier", "")
            if score > 0 and link not in seen:
                seen.add(link)
                scored.append((score, link))

        for item in anchors:
            link = normalize_si_link(base_url, item["href"])
            if not link or link in seen:
                continue
            if not is_probable_si_anchor(link, item["text"], "elsevier"):
                continue
            score = si_link_score(link, "elsevier", item["text"])
            if score > 0:
                seen.add(link)
                scored.append((score, link))

        if scored:
            scored.sort(key=lambda pair: pair[0], reverse=True)
            return unique_preserve_order([link for _, link in scored])[:max_links]

        if not expanded_once:
            expanded_once = True
            clicked = await expand_si_disclosures(page, "elsevier", 1)
            if clicked:
                deadline = max(deadline, time.monotonic() + 1.5)
                continue

        if time.monotonic() >= deadline:
            break
        await page.wait_for_timeout(500)

    # 2. Fallback to PII probe only when DOM inspection yielded nothing
    has_evidence = elsevier_has_si_text_evidence(html, anchors)
    pii = extract_elsevier_pii(base_url)
    if not pii:
        pii = await elsevier_pii_from_crossref(page, doi)
    if not pii:
        return []

    probed = await probe_elsevier_si_asset_urls(ctx, pii, has_text_evidence=has_evidence, cfg=cfg)
    if probed:
        return probed[:max_links]
    if has_evidence and ctx is None:
        return elsevier_si_candidate_urls_from_pii(pii)[:max_links]
    return []


async def try_elsevier_si_download_all(
    page: Any,
    dest_base: Path,
    stage: str = "si",
    *,
    cfg: Optional[Config] = None,
    event_bus: Any = None,
    ref: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Download bundled supplementary archive ONLY when button text passes strict whitelist."""
    dest = dest_base.with_name(f"{dest_base.name}.zip")
    try:
        chosen_idx: Optional[int] = None
        buttons = page.locator("button.download-all-button")
        deadline = time.monotonic() + (SI_WAIT_BUDGET_MS.get("elsevier", 5500) / 1000.0)
        while True:
            count = await buttons.count()
            visible_texts: list[tuple[int, str]] = []
            for idx in range(count):
                button = buttons.nth(idx)
                try:
                    if not await button.is_visible(timeout=500):
                        continue
                    text = (await button.inner_text(timeout=1_000)).strip()
                    visible_texts.append((idx, text))
                    if is_valid_elsevier_si_download_all_button(text):
                        chosen_idx = idx
                        break
                except Exception:
                    continue
            if chosen_idx is not None or time.monotonic() >= deadline:
                break
            await page.wait_for_timeout(500)

        if chosen_idx is None:
            return make_attempt(STATUS_FAILED, "elsevier_si_download_all_missing")

        button = buttons.nth(chosen_idx)
        async with page.expect_download(timeout=ELSEVIER_SI_DOWNLOAD_ALL_TIMEOUT_MS) as dl_info:
            await button.click(timeout=DL_TIMEOUT_MS)
        download = await dl_info.value
        saved = await save_asset_download(download, dest, stage, ".zip", institution_cfg=cfg)
        if saved["state"] == STATUS_DOWNLOADED and event_bus is not None:
            event_bus.emit(stage, "elsevier_si_download_all", STATUS_DOWNLOADED, url=page.url, detail=f"{saved['size_kb']} KB", ref=ref)
        return saved
    except Exception as exc:
        if is_session_closed_error(exc):
            raise
        return make_attempt(STATUS_FAILED, "elsevier_si_download_all_failed")


async def find_elsevier_pdf_selector(page: Any) -> tuple[str, str]:
    last_detail = "no_elsevier_pdf_selector"
    for sel in PDF_SELECTORS.get("elsevier", []):
        try:
            loc = page.locator(sel).first
            if await loc.count() <= 0:
                continue
            visible = await loc.is_visible(timeout=250)
            enabled = await loc.is_enabled(timeout=250)
            last_detail = f"{sel} visible={visible} enabled={enabled}"
            if visible and enabled:
                return sel, last_detail
        except Exception as exc:
            last_detail = f"{sel}: {str(exc)[:80]}"
    return "", last_detail


async def wait_for_elsevier_pdf_button_ready(page: Any, stage: str) -> str:
    start = time.monotonic()
    first_ready = ""
    while True:
        elapsed_ms = int((time.monotonic() - start) * 1000)
        sel, _ = await find_elsevier_pdf_selector(page)
        if sel and not first_ready:
            first_ready = sel
        if sel and elapsed_ms >= ELSEVIER_PRE_CLICK_MIN_WAIT_MS:
            return sel
        if elapsed_ms >= ELSEVIER_PRE_CLICK_MAX_WAIT_MS:
            return first_ready
        await page.wait_for_timeout(500)


async def wait_for_elsevier_popup_after_click(
    ctx: Any,
    known_pages: set[Any],
    stage: str,
    selector: str,
    retry_locator: Any = None,
    *,
    poll_ms: int = ELSEVIER_POPUP_POLL_MS,
) -> Optional[Any]:
    """Wait up to *poll_ms* (default 15s) for popup tab, re-clicking at 10s if needed."""
    start = time.monotonic()
    deadline = start + (poll_ms / 1000.0)
    candidate = None
    retry_sent = False

    while time.monotonic() < deadline:
        elapsed_ms = int((time.monotonic() - start) * 1000)
        try:
            new_pages = [p for p in ctx.pages if p not in known_pages and not p.is_closed()]
        except Exception:
            return None

        if new_pages:
            candidate = new_pages[-1]
            try:
                candidate_url = candidate.url or ""
            except Exception:
                candidate_url = ""
            if candidate_url and candidate_url != "about:blank":
                return candidate

        if retry_locator is not None and not retry_sent and candidate is None and elapsed_ms >= 10_000:
            retry_sent = True
            try:
                await retry_locator.click()
            except Exception:
                pass

        await asyncio.sleep(0.25)

    if candidate is not None:
        try:
            candidate_url = candidate.url or ""
        except Exception:
            candidate_url = ""
        if not candidate_url or candidate_url == "about:blank":
            await close_page_quietly(candidate)
            return None

    return candidate


async def wait_for_elsevier_popup_surface_ready(
    page: Any,
    stage: str,
    *,
    auto_mode: bool = False,
    cfg: Optional[Config] = None,
) -> str:
    start = time.monotonic()
    deadline = start + (ELSEVIER_POPUP_SETTLE_MS / 1000.0)
    last_reason = ""

    while time.monotonic() < deadline:
        for state in ("domcontentloaded", "load"):
            try:
                await page.wait_for_load_state(state, timeout=1_500)
            except Exception:
                pass

        cur_url = getattr(page, "url", "") or ""
        barrier = None
        try:
            barrier = await inspect_access_barrier(page, stage=stage, cfg=cfg)
        except Exception as exc:
            last_reason = f"barrier_check_failed:{str(exc)[:80]}"

        reason = (barrier or {}).get("reason", "")
        if reason:
            last_reason = reason
        if reason in ELSEVIER_TRANSIENT_POPUP_REASONS:
            if auto_mode:
                return reason
            await page.wait_for_timeout(1_000)
            continue

        try:
            surface = await inspect_pdf_surface(page)
        except Exception:
            surface = {}

        lowered = cur_url.lower()
        if (
            "pdf.sciencedirectassets.com" in lowered
            or "/action/showpdf" in lowered
            or surface.get("source_urls")
            or surface.get("has_download_control")
        ):
            return ""

        await page.wait_for_timeout(1_000)

    return last_reason or "elsevier_popup_settle_timeout"


async def try_elsevier_pdf(
    page: Any,
    ctx: Any,
    doi: str,
    dest: Path,
    *,
    publisher: str = "elsevier",
    cfg: Optional[Config] = None,
    auto_mode: bool = False,
    using_cloak: bool = False,
    event_bus: Any = None,
    ref: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Elsevier / Cell Press / Lancet / KeAi main PDF flow."""
    url = f"https://doi.org/{doi}"
    stage = "main_pdf"
    if event_bus is not None:
        event_bus.emit(stage, "elsevier_start", "start", url=url, detail=publisher, ref=ref)

    try:
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=max(NAV_TIMEOUT_MS, 15_000))
        except Exception as exc:
            cur = getattr(page, "url", "") or ""
            if "ERR_ABORTED" in str(exc) and any(d in cur for d in ("sciencedirect.com", "cell.com", "thelancet.com")):
                pass
            else:
                return make_attempt(STATUS_FAILED, "elsevier_goto_failed")

        await page.wait_for_timeout(200)
        await handle_access_barrier(page, stage, auto_mode=auto_mode, cfg=cfg, event_bus=event_bus, ref=ref)

        cur_url = getattr(page, "url", "") or ""
        pii = extract_elsevier_pii(cur_url)

        # Cell Press direct /action/showPdf route
        if publisher == "cell" or "cell.com" in cur_url.lower():
            if pii:
                cell_pdf = cell_showpdf_url_from_pii(pii)
                if cell_pdf:
                    cell_attempt = await try_direct_pdf(
                        page,
                        ctx,
                        cell_pdf,
                        dest,
                        stage=stage,
                        allow_navigation=True,
                        close_other_pages=False,
                        cfg=cfg,
                        auto_mode=auto_mode,
                        event_bus=event_bus,
                        ref=ref,
                    )
                    if cell_attempt["state"] != STATUS_FAILED:
                        return cell_attempt

        async def _stabilize_elsevier(p: Any) -> Optional[dict[str, Any]]:
            try:
                await p.wait_for_load_state("load", timeout=8_000)
            except Exception:
                pass
            await wait_for_elsevier_pdf_button_ready(p, stage)
            return None

        popup_attempt = await try_click_pdf(
            page,
            ctx,
            doi,
            publisher,
            dest,
            stage=stage,
            use_current_page=True,
            skip_candidate_fetch=True,
            cfg=cfg,
            auto_mode=auto_mode,
            using_cloak=using_cloak,
            event_bus=event_bus,
            ref=ref,
            pre_click_hook=_stabilize_elsevier,
        )
        if popup_attempt["state"] != STATUS_FAILED:
            return popup_attempt

        if not pii:
            return popup_attempt

        pdfft_url = elsevier_pdfft_url_from_pii(pii)
        pdfft_attempt = await try_direct_pdf(
            page,
            ctx,
            pdfft_url,
            dest,
            stage=stage,
            allow_navigation=True,
            close_other_pages=False,
            cfg=cfg,
            auto_mode=auto_mode,
            event_bus=event_bus,
            ref=ref,
        )
        if pdfft_attempt["state"] != STATUS_FAILED:
            return pdfft_attempt

        return make_attempt(STATUS_MANUAL, popup_attempt.get("reason") or "elsevier_popup_flow_failed")
    except ManualInterventionRequired as exc:
        return make_attempt(STATUS_MANUAL, exc.reason, auto_retry_page=page if auto_mode else None)
    except Exception as exc:
        if is_session_closed_error(exc):
            raise
        return make_attempt(STATUS_FAILED, str(exc)[:80])


__all__ = [
    "ELSEVIER_POPUP_CAPTURE_WAIT_MS",
    "ELSEVIER_POPUP_POLL_MS",
    "ELSEVIER_POPUP_SETTLE_MS",
    "ELSEVIER_PRE_CLICK_MAX_WAIT_MS",
    "ELSEVIER_PRE_CLICK_MIN_WAIT_MS",
    "ELSEVIER_SI_CANDIDATE_EXTENSIONS",
    "ELSEVIER_SI_CANDIDATE_LIMIT",
    "ELSEVIER_SI_DOWNLOAD_ALL_TIMEOUT_MS",
    "ELSEVIER_SI_MAX_MMC",
    "ELSEVIER_SI_NO_EVIDENCE_PROBE_EXTENSIONS",
    "ELSEVIER_TRANSIENT_POPUP_REASONS",
    "PLATFORM_NAME",
    "elsevier_article_url_from_pii",
    "elsevier_has_si_text_evidence",
    "elsevier_pdfft_url_from_pii",
    "elsevier_pii_from_crossref",
    "elsevier_si_candidate_urls_from_pii",
    "extract_elsevier_pii",
    "extract_elsevier_pii_from_blob",
    "extract_elsevier_pii_from_crossref_message",
    "find_elsevier_pdf_selector",
    "get_elsevier_si_links",
    "is_elsevier_article_surface",
    "is_valid_elsevier_si_download_all_button",
    "probe_elsevier_si_asset_urls",
    "select_elsevier_si_download_all_button_index",
    "try_elsevier_pdf",
    "try_elsevier_si_download_all",
    "wait_for_elsevier_pdf_button_ready",
    "wait_for_elsevier_popup_after_click",
    "wait_for_elsevier_popup_surface_ready",
]
