"""Universal meta/link/JSON-LD PDF discovery, generalized SI disclosures, and multi-file SI capture."""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from ref_downloader.browser.barriers import (
    ManualInterventionRequired,
    handle_access_barrier,
)
from ref_downloader.browser.capture import (
    DL_TIMEOUT_MS,
    NAV_TIMEOUT_MS,
    close_extra_pages,
    close_page_quietly,
    direct_capture_wait_cycles,
    fetch_pdf_from_viewer,
    fetch_pdf_via_page_context,
    file_sha256,
    is_retryable_navigation_error,
    is_session_closed_error,
    looks_like_valid_pdf,
    make_attempt,
    maybe_wait_for_viewer_settle,
    response_body_with_timeout,
    save_download,
    save_pdf_bytes_atomically,
    try_browser_pdf_navigation_candidate,
    try_direct_asset,
    try_direct_pdf,
    can_continue_after_navigation_error,
)
from ref_downloader.browser.cloak import cloak_si_fast_human_config
from ref_downloader.config import Config
from ref_downloader.publishers.urls import (
    PDF_SELECTORS,
    SI_DIRECT_FILE_EXTENSIONS,
    SI_REGEX_PATTERNS,
    SI_WAIT_BUDGET_MS,
    article_url,
    is_blocked_pdf_response_url,
    is_http_url,
    is_non_pdf_asset_url,
    is_probable_pdf_source_url,
    lower_unquoted,
    normalize_href,
    normalize_si_link,
    rsc_articlepdf_url_from_landing,
    unique_preserve_order,
    url_asset_extension,
)
from ref_downloader.state import (
    STATUS_DOWNLOADED,
    STATUS_FAILED,
    STATUS_IGNORED,
    STATUS_MANUAL,
    STATUS_NOT_FOUND,
)

SI_CURRENT_PAGE_CLICK_TIMEOUT_MS = int(
    os.environ.get("REF_DOWNLOADER_SI_CURRENT_PAGE_CLICK_TIMEOUT_MS", "5500")
)
GENERIC_POPUP_TIMEOUT_MS = 3_500
MAX_SI_FILES_DEFAULT = int(os.environ.get("REF_DOWNLOADER_MAX_SI_FILES", "10"))

JS_FIND_PDF_LINKS = """
(args) => {
    const allowSupplementary = !!(args && args.allowSupplementary);
    const candidates = [];
    const seen = new Set();
    const rank = (href, text) => {
        let score = 0;
        const h = href.toLowerCase();
        const t = (text || '').toLowerCase();
        if (h.includes('/doi/pdf/')) score += 5;
        if (h.includes('/article-pdf/')) score += 5;
        if (h.includes('pdfdirect')) score += 5;
        if (h.includes('pdfft')) score += 5;
        if (h.includes('/action/showpdf')) score += 5;
        if (h.includes('articlepdf')) score += 5;
        if (h.endsWith('.pdf')) score += 4;
        if (h.includes('/pdf/')) score += 4;
        if (/download\\s*pdf/.test(t)) score += 3;
        if (/view\\s*pdf/.test(t)) score += 3;
        if (/full\\s*text\\s*pdf/.test(t)) score += 3;
        if (/article\\s*pdf/.test(t)) score += 3;
        if (/\\bpdf\\b/.test(t)) score += 2;
        return score;
    };
    const blocked = (href, text) => {
        const h = href.toLowerCase();
        const t = (text || '').toLowerCase();
        if (h.includes('preview.pdf') || h.includes('ppreviews-acs') || h.includes('pb-assets') || h.includes('wechat') || h.includes('wileychem')) return true;
        if (allowSupplementary) return false;
        return h.includes('supplement') || h.includes('suppl') || h.includes('_si_')
            || h.includes('/si/') || h.includes('moesm') || h.includes('/esm/')
            || t.includes('supplementary') || t.includes('supporting information');
    };
    for (const a of document.querySelectorAll('a[href]')) {
        const href = a.href || '';
        const text = (a.textContent || '').trim();
        if (!href || blocked(href, text)) continue;
        const score = rank(href, text);
        if (score <= 0 || seen.has(href)) continue;
        seen.add(href);
        candidates.push({href, score});
    }
    candidates.sort((a, b) => b.score - a.score);
    return candidates.slice(0, 12).map(x => x.href);
}
"""


def _emit(
    event_bus: Any,
    stage: str,
    action: str,
    result: str,
    url: str = "",
    detail: str = "",
    ref: Optional[dict[str, Any]] = None,
) -> None:
    if event_bus is not None:
        event_bus.emit(stage, action, result, url=url, detail=detail, ref=ref)


def _extract_jsonld_pdf_urls(node: Any, base_url: str, out: list[str]) -> None:
    if isinstance(node, list):
        for item in node:
            _extract_jsonld_pdf_urls(item, base_url, out)
        return
    if not isinstance(node, dict):
        return

    for key in ("associatedMedia", "encoding", "hasPart"):
        val = node.get(key)
        if isinstance(val, (list, dict)):
            _extract_jsonld_pdf_urls(val, base_url, out)

    fmt = str(node.get("encodingFormat") or node.get("fileFormat") or "").lower()
    for url_key in ("contentUrl", "url"):
        raw = node.get(url_key)
        if isinstance(raw, str) and raw.strip():
            full = normalize_href(base_url, raw.strip())
            if not full or not is_http_url(full):
                continue
            if "pdf" in fmt or is_probable_pdf_source_url(full):
                if not is_blocked_pdf_response_url(full, "main_pdf"):
                    out.append(full)


def extract_meta_pdf_urls_from_html(html: str, base_url: str = "") -> list[str]:
    """Extract PDF URLs from ``<meta name="citation_pdf_url">``, ``<link rel="alternate" type="application/pdf">``, and JSON-LD."""
    if not html:
        return []
    found: list[str] = []
    soup = BeautifulSoup(html, "lxml")

    for meta in soup.find_all("meta"):
        name = str(meta.get("name") or meta.get("property") or "").strip().lower()
        if name in ("citation_pdf_url", "wkhealth_pdf_url", "eprints.document_url"):
            content = str(meta.get("content") or "").strip()
            full = normalize_href(base_url, content) if base_url else content
            if full and is_http_url(full) and not is_blocked_pdf_response_url(full, "main_pdf"):
                found.append(full)

    for link in soup.find_all("link"):
        rels = [str(r).lower() for r in (link.get("rel") or [])]
        ltype = str(link.get("type") or "").strip().lower()
        href = str(link.get("href") or "").strip()
        if href and ("pdf" in ltype) and ("alternate" in rels or not rels):
            full = normalize_href(base_url, href) if base_url else href
            if full and is_http_url(full) and not is_blocked_pdf_response_url(full, "main_pdf"):
                found.append(full)

    for script in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        raw_json = script.string or script.get_text() or ""
        if not raw_json.strip():
            continue
        try:
            data = json.loads(raw_json)
            _extract_jsonld_pdf_urls(data, base_url, found)
        except Exception:
            continue

    return unique_preserve_order(found)


async def collect_meta_pdf_urls(page: Any) -> list[str]:
    """Extract universal meta/link/JSON-LD PDF URLs from a live Playwright page."""
    base_url = getattr(page, "url", "") or ""
    found: list[str] = []
    try:
        dom_urls = await page.evaluate(
            """() => {
                const out = [];
                for (const m of document.querySelectorAll('meta[name="citation_pdf_url"], meta[name="wkhealth_pdf_url"]')) {
                    if (m.content) out.push(m.content);
                }
                for (const l of document.querySelectorAll('link[rel~="alternate"][type*="pdf" i][href]')) {
                    if (l.href) out.push(l.href);
                }
                for (const s of document.querySelectorAll('script[type*="ld+json" i]')) {
                    try {
                        const walk = (obj) => {
                            if (!obj) return;
                            if (Array.isArray(obj)) { obj.forEach(walk); return; }
                            if (typeof obj !== 'object') return;
                            const fmt = String(obj.encodingFormat || obj.fileFormat || '').toLowerCase();
                            for (const k of ['contentUrl', 'url']) {
                                if (typeof obj[k] === 'string' && (fmt.includes('pdf') || obj[k].toLowerCase().includes('.pdf'))) {
                                    out.push(obj[k]);
                                }
                            }
                            for (const k of ['associatedMedia', 'encoding', 'hasPart']) {
                                if (obj[k]) walk(obj[k]);
                            }
                        };
                        walk(JSON.parse(s.textContent || '{}'));
                    } catch (e) {}
                }
                return out;
            }"""
        )
        if isinstance(dom_urls, list):
            for u in dom_urls:
                if isinstance(u, str):
                    full = normalize_href(base_url, u.strip())
                    if full and is_http_url(full) and not is_blocked_pdf_response_url(full, "main_pdf"):
                        found.append(full)
    except Exception:
        pass
    return unique_preserve_order(found)


async def collect_candidate_urls(
    page: Any,
    publisher: str,
    allow_supplementary: bool = False,
) -> list[str]:
    """Collect ordered candidate PDF URLs: universal meta discovery -> selectors -> JS links."""
    candidates: list[str] = []
    base = getattr(page, "url", "") or ""

    # 1. Universal meta / link / JSON-LD discovery first
    candidates.extend(await collect_meta_pdf_urls(page))

    # 2. Publisher-specific CSS selectors
    for sel in PDF_SELECTORS.get(publisher, ['a:has-text("PDF")']):
        try:
            locator = page.locator(sel)
            count = min(await locator.count(), 3)
            for idx in range(count):
                href = await locator.nth(idx).get_attribute("href")
                full = normalize_href(base, href)
                if full:
                    candidates.append(full)
        except Exception:
            continue

    # 3. JS link ranker fallback
    try:
        js_urls = await page.evaluate(JS_FIND_PDF_LINKS, {"allowSupplementary": allow_supplementary})
        if isinstance(js_urls, list):
            candidates.extend([u for u in js_urls if isinstance(u, str)])
    except Exception:
        pass

    return unique_preserve_order([u for u in candidates if is_http_url(u)])


# ── SI discovery & generalized disclosure expansion ───────────────────────────

_SI_URL_TOKEN_RE = re.compile(
    r"(?:"
    r"(?:^|[/_\-.])(?:supp|suppl|supplement|supplementary|supplemental|supporting|appendix|moesm\d*|esm|mmc\d+)(?=$|[/_\-.\d])"
    r"|(?:^|[/_\-.])(?:e?si)(?:[_\-]\d+|\d+)?(?=\.[a-z0-9]{2,5}(?:$|[?#])|$|[/?#])"
    r")",
    re.IGNORECASE,
)

_SI_TEXT_TOKEN_RE = re.compile(
    r"\b(?:supplement(?:ary|al|s)?|supporting\s+(?:info|information|materials?|data|files?)|appendix|additional\s+files?)\b",
    re.IGNORECASE,
)


def _is_blocked_si_citation_url(url: str) -> bool:
    lowered = lower_unquoted(url)
    parsed = urlparse(lowered)
    host = (parsed.hostname or "").lower().rstrip(".")
    if "googlescholar" in lowered or "getftrlinkout" in lowered:
        return True
    if not host:
        return False
    if (
        host in ("doi.org", "dx.doi.org", "orcid.org", "search.crossref.org", "pubmed.ncbi.nlm.nih.gov")
        or host.endswith(".doi.org")
        or host.endswith(".orcid.org")
        or "scholar.google." in host
    ):
        return True
    return False


def _is_mdpi_si_url(url: str, publisher: str = "") -> bool:
    lowered = lower_unquoted(url)
    parsed = urlparse(lowered)
    host = (parsed.hostname or "").lower().rstrip(".")
    path = (parsed.path or "").lower()
    is_mdpi_host = host == "mdpi.com" or host.endswith(".mdpi.com")
    is_mdpi_res_host = host == "mdpi-res.com" or host.endswith(".mdpi-res.com")
    if host and not (is_mdpi_host or is_mdpi_res_host):
        return False
    if is_mdpi_res_host:
        return "suppl" in path or bool(re.search(r"[_\-]s\d{2,4}\.", path))
    if is_mdpi_host or (not host and publisher == "mdpi"):
        return bool(re.search(r"/s\d{1,3}/?$", path))
    return False


def si_link_score(url: str, publisher: str, text: str = "") -> int:
    lowered = lower_unquoted(url)
    if _is_blocked_si_citation_url(url):
        return -200
    text_lower = (text or "").lower()
    ext = url_asset_extension(url)
    is_mdpi_si = _is_mdpi_si_url(url, publisher)
    score = 0

    if publisher in ("elsevier", "cell") and re.search(r"(?:-|\b)mmc\d+\.", lowered):
        if ext.lstrip(".") not in ("pdf", "docx", "doc", "xlsx", "xls", "zip", "csv", "mp4"):
            return -100

    if publisher == "wiley" and "downloadsupplement" in lowered:
        score += 120
    if publisher == "acs" and ("/doi/suppl/" in lowered or "/article-supplement/" in lowered):
        score += 110
    if publisher == "rsc" and "rsc.org/suppdata/" in lowered:
        score += 110
    if publisher in ("nature", "springer", "bmc", "palgrave") and "static-content.springer.com/esm/" in lowered:
        score += 110
    if publisher in ("elsevier", "cell") and re.search(r"(?:-|\b)mmc\d+\.", lowered):
        score += 110
    if publisher == "aps" and "/supplemental/" in lowered:
        score += 110
    if publisher == "plos" and "type=supplementary" in lowered:
        score += 110
    if is_mdpi_si:
        score += 110

    if "type=supplementary" in lowered or re.search(r"\.s\d{3}(?:$|[&#])", lowered):
        score += 85
    if "downloadsupplement" in lowered:
        score += 80
    if "/doi/suppl/" in lowered:
        score += 75
    if "/suppdata/" in lowered:
        score += 75
    if "/supplemental/" in lowered:
        score += 75
    if "/esm/" in lowered or "_esm" in lowered:
        score += 75
    if re.search(r"mmc\d+\.", lowered):
        score += 70
    if _SI_URL_TOKEN_RE.search(urlparse(lowered).path or "") or _SI_URL_TOKEN_RE.search(urlparse(lowered).query or ""):
        score += 25
    if _SI_TEXT_TOKEN_RE.search(text_lower):
        score += 15

    # Only add file-extension bonus when an actual SI signal matched (never boost plain article PDFs!)
    if score > 0:
        if ext == ".pdf":
            score += 40
        elif ext in SI_DIRECT_FILE_EXTENSIONS:
            score += 30

    if (
        "/article/" in lowered
        and ext not in SI_DIRECT_FILE_EXTENSIONS
        and "downloadsupplement" not in lowered
        and "type=supplementary" not in lowered
        and not is_mdpi_si
    ):
        score -= 40
    if "googlescholar" in lowered or "scholar.google." in lowered or "getftrlinkout" in lowered:
        score -= 200

    return score


def extract_si_links_from_html(html: str, base_url: str, publisher: str) -> list[str]:
    links: list[str] = []
    search_html = html_lib.unescape((html or "").replace("\\/", "/"))
    patterns = list(SI_REGEX_PATTERNS.get("generic", []))
    if publisher in SI_REGEX_PATTERNS:
        patterns = SI_REGEX_PATTERNS[publisher] + patterns

    for pat in patterns:
        for match in re.findall(pat, search_html, re.IGNORECASE):
            link = match if isinstance(match, str) else match[0]
            full = normalize_si_link(base_url, link)
            if not full or _is_blocked_si_citation_url(full):
                continue
            if publisher in ("elsevier", "cell") and re.search(r"(?:-|\b)mmc\d+\.", lower_unquoted(full)):
                ext = url_asset_extension(full).lstrip(".")
                if ext not in ("pdf", "docx", "doc", "xlsx", "xls", "zip", "csv", "mp4"):
                    continue
            if full not in links:
                links.append(full)
    return links


def is_probable_si_anchor(url: str, text: str, publisher: str) -> bool:
    lowered = lower_unquoted(url)
    text_lower = (text or "").lower()
    ext = url_asset_extension(url)

    if lowered.startswith("javascript:") or lowered.endswith("#") or _is_blocked_si_citation_url(url):
        return False
    if publisher in ("elsevier", "cell") and re.search(r"(?:-|\b)mmc\d+\.", lowered):
        if ext.lstrip(".") not in ("pdf", "docx", "doc", "xlsx", "xls", "zip", "csv", "mp4"):
            return False

    if publisher == "wiley" and "downloadsupplement" in lowered:
        return True
    if publisher == "acs" and ("/doi/suppl/" in lowered or "/article-supplement/" in lowered):
        return True
    if publisher == "rsc" and "rsc.org/suppdata/" in lowered:
        return True
    if publisher in ("nature", "springer", "bmc", "palgrave") and "static-content.springer.com/esm/" in lowered:
        return True
    if publisher in ("elsevier", "cell") and re.search(r"(?:-|\b)mmc\d+\.", lowered):
        return True
    if publisher == "aps" and "/supplemental/" in lowered:
        return True
    if publisher == "plos" and (
        "type=supplementary" in lowered
        or re.search(r"\.s\d{3}(?:$|[&#])", lowered)
    ):
        return True
    if _is_mdpi_si_url(url, publisher):
        return True

    generic_route_hit = any(
        token in lowered
        for token in (
            "downloadsupplement",
            "/doi/suppl/",
            "/suppdata/",
            "/supplemental/",
            "/esm/",
            "_esm",
            "type=supplementary",
        )
    )
    if generic_route_hit:
        return True
    if re.search(r"journal\.(?:pone|ppat|pgen|pbio|pcbi|pntd|pmed)\.\d+\.s\d{3}\b", lowered):
        return True

    path_q = (urlparse(lowered).path or "") + "?" + (urlparse(lowered).query or "")
    if ext in SI_DIRECT_FILE_EXTENSIONS and _SI_URL_TOKEN_RE.search(path_q):
        return True

    if ext in SI_DIRECT_FILE_EXTENSIONS and _SI_TEXT_TOKEN_RE.search(text_lower):
        return True

    return False


async def collect_anchor_records(page: Any) -> list[dict[str, str]]:
    try:
        anchors = await page.evaluate(
            """() => Array.from(document.querySelectorAll('a[href], source[src], video[src]')).map((a) => ({
                href: a.href || a.src || '',
                text: (a.textContent || '').trim(),
            }))"""
        )
    except Exception:
        anchors = []
    if not isinstance(anchors, list):
        return []
    out: list[dict[str, str]] = []
    for item in anchors:
        if not isinstance(item, dict):
            continue
        href = (item.get("href") or "").strip()
        if href:
            out.append({"href": href, "text": (item.get("text") or "").strip()})
    return out


async def expand_si_disclosures(
    page: Any,
    publisher: str = "",
    pass_no: int = 1,
    *,
    event_bus: Any = None,
    ref: Optional[dict[str, Any]] = None,
) -> int:
    """Generalized SI disclosure/accordion/tab expander across ALL publishers."""
    try:
        result = await page.evaluate(
            """() => {
                const textRe = /supporting\\s+information|supporting\\s+material|supporting\\s+materials|supplementary\\s+information|supplementary\\s+material|supplementary\\s+materials|supplementary\\s+data|supplementary\\s+files|supplemental\\s+material|electronic\\s+supplementary|additional\\s+files|appendix\\s+a|\\bextras\\b/i;
                const skipHrefRe = /downloadSupplement|\\/doi\\/pdf|\\/doi\\/epdf|pdfdirect|mmc\\d+\\.|\\.(?:pdf|zip|docx?|xlsx?|mp4)(?:$|[?#])/i;
                const selectors = [
                    'button',
                    'summary',
                    'details:not([open]) > summary',
                    '[role="button"]',
                    '[role="tab"]',
                    '[aria-expanded]',
                    '[aria-controls]',
                    'a[href^="#"]',
                    'a[aria-controls]',
                    '[data-toggle="collapse"]',
                    '[data-bs-toggle="collapse"]',
                    '.accordion__control',
                    '.accordion__button',
                    '.accordion__heading',
                    '.accordion__title'
                ].join(',');
                const nodes = Array.from(document.querySelectorAll(selectors));
                const clicked = [];

                for (const el of nodes) {
                    const text = [
                        el.innerText,
                        el.textContent,
                        el.getAttribute('aria-label'),
                        el.getAttribute('title'),
                        el.getAttribute('aria-controls'),
                        el.id
                    ].filter(Boolean).join(' ').replace(/\\s+/g, ' ').trim();
                    const href = el.href || el.getAttribute('href') || '';
                    if (!textRe.test(text)) continue;
                    if (skipHrefRe.test(href)) continue;
                    if (/download\\s+all\\s+(?:images|figures|tables)/i.test(text)) continue;

                    const expanded = (el.getAttribute('aria-expanded') || '').toLowerCase();
                    if (expanded === 'true') continue;
                    const parentDetails = el.closest('details');
                    if (parentDetails && parentDetails.hasAttribute('open') && el.tagName.toLowerCase() === 'summary') continue;

                    try {
                        el.scrollIntoView({block: 'center', inline: 'nearest'});
                        el.click();
                        clicked.push(`${el.tagName.toLowerCase()}:${text.slice(0, 100)}:${expanded || 'na'}`);
                    } catch (e) {}
                    if (clicked.length >= 6) break;
                }
                return clicked;
            }"""
        )
    except Exception as exc:
        _emit(event_bus, "si", "expand_disclosure", STATUS_FAILED, getattr(page, "url", ""), str(exc)[:120], ref=ref)
        return 0

    if not isinstance(result, list):
        result = []
    count = len(result)
    _emit(
        event_bus,
        "si",
        "expand_disclosure",
        "clicked" if count else "no_match",
        getattr(page, "url", ""),
        f"pub={publisher} pass={pass_no} | " + " || ".join(result[:3]),
        ref=ref,
    )
    if count:
        await page.wait_for_timeout(800)
    return count


async def get_si_links(
    page: Any,
    publisher: str = "",
    doi: str = "",
    ctx: Any = None,
    *,
    max_links: int = MAX_SI_FILES_DEFAULT,
    event_bus: Any = None,
    ref: Optional[dict[str, Any]] = None,
) -> list[str]:
    """Collect ranked SI candidate URLs from DOM + generalized disclosure expansion."""
    base_url = getattr(page, "url", "") or ""
    budget_ms = SI_WAIT_BUDGET_MS.get(publisher, 1000)
    deadline = time.monotonic() + (budget_ms / 1000.0)
    best_links: list[str] = []
    expand_passes = 0

    try:
        await page.wait_for_load_state("load", timeout=min(8_000, NAV_TIMEOUT_MS + 3_000))
    except Exception:
        pass

    while True:
        try:
            base_url = page.url or base_url
            html = await page.content()
        except Exception:
            if time.monotonic() >= deadline:
                return best_links[:max_links]
            await page.wait_for_timeout(400)
            continue

        anchors = await collect_anchor_records(page)
        scored: list[tuple[int, str]] = []
        seen: set[str] = set()

        for link in extract_si_links_from_html(html, base_url, publisher):
            score = si_link_score(link, publisher, "")
            if score > 0 and link not in seen:
                seen.add(link)
                scored.append((score, link))

        for item in anchors:
            link = normalize_si_link(base_url, item["href"])
            if not link or link in seen:
                continue
            if not is_probable_si_anchor(link, item["text"], publisher):
                continue
            score = si_link_score(link, publisher, item["text"])
            if score <= 0:
                continue
            seen.add(link)
            scored.append((score, link))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        links = unique_preserve_order([link for _, link in scored])
        if links:
            best_links = links
            return links[:max_links]

        if expand_passes < 2:
            expand_passes += 1
            clicked = await expand_si_disclosures(page, publisher, expand_passes, event_bus=event_bus, ref=ref)
            if clicked:
                deadline = max(deadline, time.monotonic() + 1.5)
                continue

        if time.monotonic() >= deadline:
            return best_links[:max_links]
        await page.wait_for_timeout(400)


# ── Current-page SI click helper ──────────────────────────────────────────────

async def mark_current_page_si_anchor(page: Any, url: str, token: str) -> Optional[dict[str, str]]:
    try:
        result = await page.evaluate(
            """({url, token}) => {
                const visible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    if (style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity || 1) === 0) return false;
                    return !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
                };
                const normalize = (value) => {
                    try {
                        const parsed = new URL(value || '', document.baseURI);
                        parsed.hash = '';
                        return parsed.href;
                    } catch (e) {
                        return String(value || '');
                    }
                };
                const loose = (value) => {
                    try {
                        return decodeURIComponent(String(value || '')).replace(/&amp;/g, '&');
                    } catch (e) {
                        return String(value || '').replace(/&amp;/g, '&');
                    }
                };
                const needle = normalize(url);
                const looseNeedle = loose(needle);
                const anchors = Array.from(document.querySelectorAll('a[href]'));
                for (const a of anchors) {
                    a.removeAttribute('data-ref-downloader-si-click');
                }
                const matches = anchors.filter((a) => {
                    const raw = a.getAttribute('href') || '';
                    const href = normalize(raw || a.href);
                    if (href === needle || normalize(a.href) === needle) return true;
                    if (loose(href) === looseNeedle || loose(a.href) === looseNeedle) return true;
                    const rawTrimmed = raw.trim();
                    if (rawTrimmed.length < 20) return false;
                    if (!/downloadSupplement|supplement|suppl|_si_|\\.pdf/i.test(rawTrimmed)) return false;
                    return looseNeedle.includes(loose(rawTrimmed)) || loose(url).includes(loose(rawTrimmed));
                });
                const target = matches.find(visible) || matches[0];
                if (!target) return null;
                target.setAttribute('data-ref-downloader-si-click', token);
                return {
                    href: target.href || target.getAttribute('href') || '',
                    text: (target.innerText || target.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 160),
                    visible: visible(target) ? '1' : '0',
                };
            }""",
            {"url": url, "token": token},
        )
    except Exception:
        return None
    return {str(k): str(v) for k, v in result.items()} if isinstance(result, dict) else None


async def try_current_page_si_pdf_click(
    page: Any,
    ctx: Any,
    url: str,
    dest: Path,
    stage: str = "si",
    timeout: int = SI_CURRENT_PAGE_CLICK_TIMEOUT_MS,
    *,
    main_pdf_path: Optional[Path] = None,
    cfg: Optional[Config] = None,
    auto_mode: bool = False,
    using_cloak: bool = False,
    event_bus: Any = None,
    ref: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Click an SI anchor directly on the current page using page-scoped listeners."""
    token = f"refdl-si-{int(time.time() * 1000)}"
    selector = f'a[data-ref-downloader-si-click="{token}"]'
    target = await mark_current_page_si_anchor(page, url, token)
    if not target:
        return make_attempt(STATUS_FAILED, "current_page_si_link_missing")

    pdf_body: Optional[bytes] = None
    dl_obj: Any = None
    keep_popup: Optional[Any] = None
    popup_pages: list[Any] = []

    async def on_response(resp: Any) -> None:
        nonlocal pdf_body
        try:
            if is_blocked_pdf_response_url(getattr(resp, "url", ""), stage):
                return
            ct = resp.headers.get("content-type", "")
            if "pdf" in ct.lower() and resp.ok and pdf_body is None:
                pdf_body = await response_body_with_timeout(resp)
        except Exception:
            pass

    def on_download(dl: Any) -> None:
        nonlocal dl_obj
        if dl_obj is None:
            dl_obj = dl

    def on_popup(popup: Any) -> None:
        popup_pages.append(popup)

    # P0 FIX: Strictly page-scoped listeners (never ctx.on("response"))
    page.on("response", on_response)
    page.on("download", on_download)
    page.on("popup", on_popup)

    try:
        click_kwargs: dict[str, Any] = {"timeout": timeout}
        if using_cloak:
            click_kwargs["human_config"] = cloak_si_fast_human_config()
        try:
            await page.click(selector, **click_kwargs)
        except Exception:
            clicked = await page.evaluate(
                """(token) => {
                    const link = document.querySelector(`a[data-ref-downloader-si-click="${token}"]`);
                    if (!link) return false;
                    link.scrollIntoView({block: 'center', inline: 'nearest'});
                    link.click();
                    return true;
                }""",
                token,
            )
            if not clicked:
                return make_attempt(STATUS_FAILED, "current_page_si_click_failed")

        await page.wait_for_timeout(250)
        try:
            await handle_access_barrier(page, stage, auto_mode=auto_mode, cfg=cfg, event_bus=event_bus, ref=ref)
        except ManualInterventionRequired as exc:
            return make_attempt(STATUS_MANUAL, exc.reason, auto_retry_page=page if auto_mode else None)

        wait_cycles = max(20, direct_capture_wait_cycles(getattr(page, "url", "") or url, stage))
        for _ in range(wait_cycles):
            if dl_obj or pdf_body or popup_pages:
                break
            await page.wait_for_timeout(200)

        if dl_obj:
            saved = await save_download(dl_obj, dest, stage, main_pdf_path=main_pdf_path, institution_cfg=cfg)
            if saved["state"] == STATUS_DOWNLOADED:
                return saved

        if pdf_body and len(pdf_body) > 5000:
            ok, reason = save_pdf_bytes_atomically(
                pdf_body,
                dest,
                stage,
                main_pdf_path=main_pdf_path,
                institution_cfg=cfg,
            )
            if ok:
                return make_attempt(STATUS_DOWNLOADED, "current_page_si_response_body", len(pdf_body) // 1024, path=str(dest))

        for popup in popup_pages:
            try:
                await popup.wait_for_load_state("domcontentloaded", timeout=5_000)
            except Exception:
                pass
            try:
                await handle_access_barrier(popup, stage, auto_mode=auto_mode, cfg=cfg, event_bus=event_bus, ref=ref)
            except ManualInterventionRequired as exc:
                keep_popup = popup
                return make_attempt(STATUS_MANUAL, exc.reason, auto_retry_page=popup)
            popup_attempt = await fetch_pdf_from_viewer(
                popup,
                ctx,
                dest,
                stage,
                main_pdf_path=main_pdf_path,
                cfg=cfg,
                event_bus=event_bus,
                ref=ref,
            )
            if popup_attempt["state"] != STATUS_FAILED:
                return popup_attempt

        viewer_attempt = await fetch_pdf_from_viewer(
            page,
            ctx,
            dest,
            stage,
            main_pdf_path=main_pdf_path,
            cfg=cfg,
            event_bus=event_bus,
            ref=ref,
        )
        if viewer_attempt["state"] != STATUS_FAILED:
            return viewer_attempt

        return make_attempt(STATUS_FAILED, "current_page_si_no_pdf")
    except ManualInterventionRequired as exc:
        return make_attempt(STATUS_MANUAL, exc.reason, auto_retry_page=page if auto_mode else None)
    finally:
        try:
            page.remove_listener("response", on_response)
            page.remove_listener("download", on_download)
            page.remove_listener("popup", on_popup)
        except Exception:
            pass
        for popup in popup_pages:
            if popup is not keep_popup:
                await close_page_quietly(popup)


# ── Main PDF selector click flow (page-scoped) ───────────────────────────────

def prioritized_browser_navigation_candidates(
    publisher: str,
    current_url: str,
    candidates: list[str],
    surface: Optional[dict[str, Any]] = None,
) -> list[str]:
    urls = list(candidates or [])
    if surface:
        urls = list(surface.get("anchor_pdf_urls") or []) + urls
    urls = unique_preserve_order([u for u in urls if is_probable_pdf_source_url(u)])
    return urls[:4]


async def try_click_pdf(
    page: Any,
    ctx: Any,
    doi: str,
    publisher: str,
    dest: Path,
    stage: str = "main_pdf",
    use_current_page: bool = False,
    skip_candidate_fetch: bool = False,
    *,
    main_pdf_path: Optional[Path] = None,
    cfg: Optional[Config] = None,
    auto_mode: bool = False,
    using_cloak: bool = False,
    event_bus: Any = None,
    ref: Optional[dict[str, Any]] = None,
    candidate_filter: Optional[Callable[[list[str], str, str], tuple[list[str], list[dict[str, str]]]]] = None,
    page_context_fetch_only: bool = False,
    pre_click_hook: Optional[Callable[[Any], Awaitable[Optional[dict[str, Any]]]]] = None,
) -> dict[str, Any]:
    """Visit article page (or reuse current), try meta/candidate URLs, click PDF selector with page-scoped capture."""
    url = article_url(doi, publisher)
    pdf_body: Optional[bytes] = None
    dl_obj: Any = None
    new_page_result: Any = None
    preexisting_pages = set(getattr(ctx, "pages", []) or [])
    protected_popup_pages: set[Any] = set()
    popup_pages_seen: list[Any] = []

    async def on_response(resp: Any) -> None:
        nonlocal pdf_body
        try:
            if is_blocked_pdf_response_url(getattr(resp, "url", ""), stage):
                return
            ct = resp.headers.get("content-type", "")
            if "pdf" in ct.lower() and resp.ok and pdf_body is None:
                pdf_body = await response_body_with_timeout(resp)
        except Exception:
            pass

    def on_download(dl: Any) -> None:
        nonlocal dl_obj
        if dl_obj is None:
            dl_obj = dl

    def on_popup(popup: Any) -> None:
        popup_pages_seen.append(popup)

    async def inspect_new_pdf_page(new_p: Any) -> Any:
        nonlocal new_page_result
        keep_new_page = False
        new_page_pdf_bytes: Optional[bytes] = None

        async def grab_new(r: Any) -> None:
            nonlocal new_page_pdf_bytes
            try:
                if is_blocked_pdf_response_url(getattr(r, "url", ""), stage):
                    return
                ct2 = r.headers.get("content-type", "")
                if "pdf" in ct2.lower() and r.ok and new_page_pdf_bytes is None:
                    new_page_pdf_bytes = await response_body_with_timeout(r)
            except Exception:
                pass

        grab_handler = grab_new
        try:
            # Attach listener immediately so PDF responses arriving during load aren't missed
            new_p.on("response", grab_handler)
            await new_p.wait_for_load_state("domcontentloaded", timeout=8_000)
            try:
                await new_p.wait_for_load_state("load", timeout=8_000)
            except Exception:
                pass
            await new_p.wait_for_timeout(800)

            try:
                await handle_access_barrier(new_p, stage, auto_mode=auto_mode, cfg=cfg, event_bus=event_bus, ref=ref)
            except ManualInterventionRequired as exc:
                keep_new_page = True
                protected_popup_pages.add(new_p)
                return make_attempt(
                    STATUS_MANUAL,
                    exc.reason,
                    auto_retry_page=new_p if auto_mode else None,
                    manual_page=new_p,
                )

            if new_page_pdf_bytes is None:
                await new_p.wait_for_timeout(2_500)

            if new_page_pdf_bytes and len(new_page_pdf_bytes) > 5000:
                ok, reason = save_pdf_bytes_atomically(
                    new_page_pdf_bytes,
                    dest,
                    stage,
                    main_pdf_path=main_pdf_path,
                    institution_cfg=cfg,
                )
                if ok:
                    kb = len(new_page_pdf_bytes) // 1024
                    _emit(event_bus, stage, "new_tab_pdf", STATUS_DOWNLOADED, new_p.url, f"{kb} KB", ref=ref)
                    return make_attempt(STATUS_DOWNLOADED, "new_tab_pdf", kb, path=str(dest))

            popup_url = getattr(new_p, "url", "") or ""
            if is_probable_pdf_source_url(popup_url):
                direct_pop = await try_direct_pdf(
                    new_p,
                    ctx,
                    popup_url,
                    dest,
                    stage=stage,
                    allow_navigation=False,
                    main_pdf_path=main_pdf_path,
                    cfg=cfg,
                    auto_mode=auto_mode,
                    event_bus=event_bus,
                    ref=ref,
                )
                if direct_pop["state"] == STATUS_DOWNLOADED:
                    return direct_pop

            viewer_pop = await fetch_pdf_from_viewer(
                new_p,
                ctx,
                dest,
                stage,
                main_pdf_path=main_pdf_path,
                cfg=cfg,
                event_bus=event_bus,
                ref=ref,
            )
            if viewer_pop["state"] == STATUS_MANUAL:
                keep_new_page = True
                protected_popup_pages.add(new_p)
                viewer_pop["auto_retry_page"] = new_p if auto_mode else None
                viewer_pop["manual_page"] = new_p
            return viewer_pop
        except Exception as exc:
            if is_session_closed_error(exc):
                raise
            return make_attempt(STATUS_FAILED, "popup_inspection_failed")
        finally:
            if grab_handler is not None:
                try:
                    new_p.remove_listener("response", grab_handler)
                except Exception:
                    pass
            if not keep_new_page:
                await close_page_quietly(new_p)

    try:
        nav_timeout = max(NAV_TIMEOUT_MS, 15_000)
        if not use_current_page:
            _emit(event_bus, stage, "article_open", "start", url, publisher, ref=ref)
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=nav_timeout)
            except Exception as exc:
                err_text = str(exc)
                if is_retryable_navigation_error(err_text):
                    await page.wait_for_timeout(1_000)
                    try:
                        await page.goto(url, wait_until="domcontentloaded", timeout=nav_timeout)
                        err_text = ""
                    except Exception as retry_e:
                        err_text = str(retry_e)
                if err_text and not can_continue_after_navigation_error(err_text, getattr(page, "url", "")):
                    _emit(event_bus, stage, "article_open", STATUS_FAILED, url, err_text[:120], ref=ref)
                    return make_attempt(STATUS_FAILED, "article_goto_failed")
            await page.wait_for_timeout(200)
        else:
            _emit(event_bus, stage, "article_open", "reuse_current_page", getattr(page, "url", ""), publisher, ref=ref)

        if pre_click_hook is not None:
            hook_res = await pre_click_hook(page)
            if hook_res is not None:
                return hook_res

        await handle_access_barrier(page, stage, auto_mode=auto_mode, cfg=cfg, event_bus=event_bus, ref=ref)

        # P0 FIX: Attach ONLY page-scoped listeners (NEVER ctx.on("response"))
        page.on("response", on_response)
        page.on("download", on_download)
        page.on("popup", on_popup)

        raw_candidates = await collect_candidate_urls(page, publisher)
        if not raw_candidates:
            # Handle JS-hydrated pages (e.g. Silverchair RSC populating citation_pdf_url ~1s after domcontentloaded)
            for _ in range(8):
                await page.wait_for_timeout(300)
                raw_candidates = await collect_candidate_urls(page, publisher)
                if raw_candidates:
                    break
        if stage == "main_pdf" and isinstance(ref, dict):
            for tdm_u in ref.get("crossref_tdm_urls") or []:
                if isinstance(tdm_u, str) and is_http_url(tdm_u) and (
                    tdm_u.lower().endswith(".pdf") or "/article-pdf/" in tdm_u.lower()
                ):
                    if tdm_u not in raw_candidates:
                        raw_candidates.append(tdm_u)
        candidates = raw_candidates
        rejected_candidates: list[dict[str, str]] = []
        if candidate_filter is not None:
            candidates, rejected_candidates = candidate_filter(raw_candidates, getattr(page, "url", ""), doi)

        if not skip_candidate_fetch:
            for idx_cand, href in enumerate(candidates):
                if href.startswith("javascript:"):
                    continue
                if page_context_fetch_only:
                    fetch_only = await fetch_pdf_via_page_context(
                        page,
                        href,
                        dest,
                        stage,
                        f"{publisher}_page_context_fetch",
                        main_pdf_path=main_pdf_path,
                        institution_cfg=cfg,
                        event_bus=event_bus,
                        ref=ref,
                    )
                    if (
                        publisher == "wiley"
                        and stage == "main_pdf"
                        and fetch_only["state"] == STATUS_FAILED
                        and "/doi/abs/" in (getattr(page, "url", "") or "").lower()
                        and idx_cand >= 1
                    ):
                        return make_attempt(STATUS_MANUAL, "institutional_login_required")
                else:
                    fetch_only = await try_direct_pdf(
                        page,
                        ctx,
                        href,
                        dest,
                        stage=stage,
                        allow_navigation=False,
                        main_pdf_path=main_pdf_path,
                        cfg=cfg,
                        auto_mode=auto_mode,
                        event_bus=event_bus,
                        ref=ref,
                    )
                if fetch_only["state"] != STATUS_FAILED:
                    return fetch_only

        clicked = False
        click_selector = None
        popup_expected = False
        for sel in PDF_SELECTORS.get(publisher, ['a:has-text("PDF")']):
            try:
                el = page.locator(sel).first
                if await el.count() <= 0:
                    continue
                click_selector = sel
                try:
                    popup_expected = await el.evaluate(
                        """(node) => {
                            const target = (node.getAttribute('target') || '').toLowerCase();
                            const aria = (node.getAttribute('aria-label') || '').toLowerCase();
                            return target === '_blank' || aria.includes('opens in a new window');
                        }"""
                    )
                except Exception:
                    popup_expected = False

                popup_page = None
                popup_timeout = 8_000 if popup_expected else GENERIC_POPUP_TIMEOUT_MS
                try:
                    async with page.expect_popup(timeout=popup_timeout) as popup_info:
                        if using_cloak and stage == "main_pdf":
                            originals = getattr(page, "_original", None)
                            native_click = getattr(originals, "click", None)
                            if native_click:
                                await native_click(sel)
                            else:
                                await el.click(timeout=3_000)
                        else:
                            await el.click(timeout=3_000)
                        clicked = True
                    popup_page = await popup_info.value
                except Exception:
                    if not clicked:
                        await el.click(timeout=3_000)
                        clicked = True
                    if popup_pages_seen:
                        popup_page = popup_pages_seen[-1]

                if clicked:
                    _emit(event_bus, stage, "selector_click", "clicked", getattr(page, "url", ""), sel, ref=ref)
                    if popup_page is not None:
                        new_page_result = await inspect_new_pdf_page(popup_page)
                    break
            except Exception:
                continue

        if clicked:
            await page.wait_for_timeout(200)
            await handle_access_barrier(page, stage, auto_mode=auto_mode, cfg=cfg, event_bus=event_bus, ref=ref)

            wait_cycles = 40 if popup_expected else 20
            for _ in range(wait_cycles):
                if dl_obj or pdf_body or new_page_result:
                    break
                await page.wait_for_timeout(200)

            if dl_obj:
                saved = await save_download(dl_obj, dest, stage, main_pdf_path=main_pdf_path, institution_cfg=cfg)
                if saved["state"] == STATUS_DOWNLOADED:
                    return saved

            if isinstance(new_page_result, dict) and new_page_result.get("state") != STATUS_FAILED:
                return new_page_result

            if pdf_body and len(pdf_body) > 5000:
                ok, reason = save_pdf_bytes_atomically(
                    pdf_body,
                    dest,
                    stage,
                    main_pdf_path=main_pdf_path,
                    institution_cfg=cfg,
                )
                if ok:
                    return make_attempt(STATUS_DOWNLOADED, "response_body", len(pdf_body) // 1024, path=str(dest))

            await maybe_wait_for_viewer_settle(page, stage, "post_click", event_bus=event_bus, ref=ref)
            viewer_attempt = await fetch_pdf_from_viewer(
                page,
                ctx,
                dest,
                stage,
                main_pdf_path=main_pdf_path,
                cfg=cfg,
                event_bus=event_bus,
                ref=ref,
            )
            if viewer_attempt["state"] == STATUS_DOWNLOADED:
                return viewer_attempt
            if viewer_attempt["state"] == STATUS_MANUAL and viewer_attempt["reason"] != "viewer_capture_failed":
                return viewer_attempt

            if candidates:
                nav_candidates = prioritized_browser_navigation_candidates(publisher, getattr(page, "url", ""), candidates)
                for nav_url in nav_candidates:
                    nav_attempt = await try_browser_pdf_navigation_candidate(
                        ctx,
                        nav_url,
                        dest,
                        stage,
                        main_pdf_path=main_pdf_path,
                        cfg=cfg,
                        auto_mode=auto_mode,
                        event_bus=event_bus,
                        ref=ref,
                    )
                    if nav_attempt["state"] != STATUS_FAILED:
                        return nav_attempt

            if viewer_attempt["state"] == STATUS_MANUAL:
                return viewer_attempt

        if candidates and not skip_candidate_fetch:
            for href in candidates[:4]:
                if not is_http_url(href):
                    continue
                nav_attempt = await try_direct_pdf(
                    page,
                    ctx,
                    href,
                    dest,
                    stage=stage,
                    allow_navigation=True,
                    main_pdf_path=main_pdf_path,
                    cfg=cfg,
                    auto_mode=auto_mode,
                    event_bus=event_bus,
                    ref=ref,
                )
                if nav_attempt["state"] != STATUS_FAILED:
                    return nav_attempt

        if not clicked and (not candidates or skip_candidate_fetch):
            cur_url_lower = (getattr(page, "url", "") or "").lower()
            if stage == "main_pdf" and (
                (publisher == "acs" and "/article-abstract/" in cur_url_lower)
                or (publisher == "wiley" and "/doi/abs/" in cur_url_lower)
                or (publisher in ("ecs", "iop") and "iopscience.iop.org/article/" in cur_url_lower)
            ):
                return make_attempt(STATUS_MANUAL, "institutional_login_required")
            reason = "wiley_candidate_rejected" if publisher == "wiley" and rejected_candidates else "no_pdf_button_found"
            return make_attempt(STATUS_FAILED, reason)

        return make_attempt(STATUS_FAILED, "no_pdf_captured_after_click")
    except ManualInterventionRequired as exc:
        return make_attempt(STATUS_MANUAL, exc.reason)
    except Exception as exc:
        if is_session_closed_error(exc):
            raise
        _emit(event_bus, stage, "try_click_pdf", STATUS_FAILED, getattr(page, "url", ""), str(exc)[:120], ref=ref)
        return make_attempt(STATUS_FAILED, str(exc)[:80])
    finally:
        try:
            page.remove_listener("response", on_response)
            page.remove_listener("download", on_download)
            page.remove_listener("popup", on_popup)
        except Exception:
            pass
        await close_extra_pages(ctx, page, keep_pages=preexisting_pages | protected_popup_pages)


# ── Multi-file SI capture engine ──────────────────────────────────────────────

def next_si_asset_path(si_base: Path, saved_count: int, ext: str) -> Path:
    """Return ``{stem}_SI{ext}`` for first file and ``{stem}_SI_{n}{ext}`` for subsequent files."""
    clean_ext = ext if ext.startswith(".") else f".{ext}"
    if saved_count <= 0:
        return si_base.with_name(f"{si_base.name}{clean_ext}")
    return si_base.with_name(f"{si_base.name}_{saved_count + 1}{clean_ext}")


def _page_matches_article(page_url: str, doi: str, publisher: str) -> bool:
    if not page_url or page_url == "about:blank" or page_url.startswith("chrome-error:"):
        return False
    lowered = lower_unquoted(page_url)
    if any(tok in lowered for tok in ("/pdf", "/pdfft", "/epdf", "pdfdirect", "stamp.jsp", "showlogin", "/login")):
        return False
    doi_l = (doi or "").strip().lower()
    if doi_l and doi_l in lowered:
        return True
    if publisher == "nature" and doi_l.startswith("10.1038/"):
        nature_slug = doi_l.split("/", 1)[1].replace(".", "")
        if nature_slug and f"/articles/{nature_slug}" in lowered:
            return True
    if publisher == "rsc":
        from ref_downloader.publishers.urls import rsc_article_parts_from_doi

        parts = rsc_article_parts_from_doi(doi_l)
        if parts and parts[2] and parts[2] in lowered and rsc_articlepdf_url_from_landing(page_url) is not None:
            return True
    if publisher in ("elsevier", "cell"):
        if re.search(r"/pii/[A-Za-z0-9()\-]+|/fulltext/S[0-9X()\-]+", page_url or "", re.IGNORECASE):
            return True
    return False


async def ensure_landing_page_for_si(
    page: Any,
    doi: str,
    publisher: str,
    *,
    auto_mode: bool = False,
    cfg: Optional[Config] = None,
    event_bus: Any = None,
    ref: Optional[dict[str, Any]] = None,
) -> None:
    """Reuse already-open article landing page when possible; only navigate if needed."""
    cur_url = getattr(page, "url", "") or ""
    if _page_matches_article(cur_url, doi, publisher):
        _emit(event_bus, "si", "article_open", "reuse_landing_page", cur_url, publisher, ref=ref)
        await handle_access_barrier(page, "si", auto_mode=auto_mode, cfg=cfg, event_bus=event_bus, ref=ref)
        return

    landing = article_url(doi, publisher)
    _emit(event_bus, "si", "article_open", "start", landing, "", ref=ref)
    nav_timeout = max(NAV_TIMEOUT_MS, 15_000)
    try:
        await page.goto(landing, wait_until="domcontentloaded", timeout=nav_timeout)
    except Exception as exc:
        err_text = str(exc)
        if is_retryable_navigation_error(err_text):
            await page.wait_for_timeout(1_000)
            try:
                await page.goto(landing, wait_until="domcontentloaded", timeout=nav_timeout)
                err_text = ""
            except Exception as retry_e:
                err_text = str(retry_e)
        if err_text and not can_continue_after_navigation_error(err_text, getattr(page, "url", "")):
            raise
    await page.wait_for_timeout(200)
    if (publisher or "").lower() in ("aip", "avs"):
        from ref_downloader.publishers.silverchair import wait_for_aip_loading_page

        await wait_for_aip_loading_page(page, stage="si")
    await handle_access_barrier(page, "si", auto_mode=auto_mode, cfg=cfg, event_bus=event_bus, ref=ref)


async def capture_multi_si_files(
    page: Any,
    ctx: Any,
    ref: dict[str, Any],
    si_base: Path,
    si_links: list[str],
    *,
    main_pdf_path: Optional[Path] = None,
    max_files: int = MAX_SI_FILES_DEFAULT,
    cfg: Optional[Config] = None,
    auto_mode: bool = False,
    using_cloak: bool = False,
    event_bus: Any = None,
) -> dict[str, Any]:
    """Download ALL distinct valid SI files up to *max_files*, deduplicating by URL + SHA256."""
    publisher = str(ref.get("publisher") or "").lower()
    seen_urls: set[str] = set()
    seen_hashes: set[str] = set()
    if main_pdf_path is not None and main_pdf_path.is_file():
        try:
            seen_hashes.add(file_sha256(main_pdf_path))
        except Exception:
            pass

    saved_files: list[Path] = []
    last_attempt: dict[str, Any] = make_attempt(STATUS_FAILED, "no_si_candidate_downloaded")
    total_kb = 0

    for candidate_url in si_links:
        if len(saved_files) >= max_files:
            break
        norm_url = normalize_si_link(getattr(page, "url", "") or candidate_url, candidate_url) or candidate_url
        if norm_url in seen_urls:
            continue
        seen_urls.add(norm_url)

        ext = url_asset_extension(norm_url) or ".pdf"
        dest_for_idx = next_si_asset_path(si_base, len(saved_files), ext)
        dest_base_for_idx = (
            si_base
            if len(saved_files) <= 0
            else si_base.with_name(f"{si_base.name}_{len(saved_files) + 1}")
        )

        if is_non_pdf_asset_url(norm_url):
            attempt = await try_direct_asset(
                page,
                ctx,
                norm_url,
                dest_base_for_idx,
                stage="si",
                cfg=cfg,
                auto_mode=auto_mode,
                main_pdf_path=main_pdf_path,
                event_bus=event_bus,
                ref=ref,
            )
        elif publisher == "science" and "science.org/doi/suppl/" in lower_unquoted(norm_url):
            attempt = await fetch_pdf_via_page_context(
                page,
                norm_url,
                dest_for_idx,
                "si",
                "science_si_page_context_fetch",
                main_pdf_path=main_pdf_path,
                institution_cfg=cfg,
                event_bus=event_bus,
                ref=ref,
            )
            if attempt["state"] == STATUS_FAILED:
                attempt = await try_direct_pdf(
                    page,
                    ctx,
                    norm_url,
                    dest_for_idx,
                    stage="si",
                    allow_navigation=True,
                    main_pdf_path=main_pdf_path,
                    cfg=cfg,
                    auto_mode=auto_mode,
                    event_bus=event_bus,
                    ref=ref,
                )
        elif publisher == "wiley" and "downloadsupplement" in lower_unquoted(norm_url):
            attempt = await try_current_page_si_pdf_click(
                page,
                ctx,
                norm_url,
                dest_for_idx,
                stage="si",
                main_pdf_path=main_pdf_path,
                cfg=cfg,
                auto_mode=auto_mode,
                using_cloak=using_cloak,
                event_bus=event_bus,
                ref=ref,
            )
            if attempt["state"] == STATUS_FAILED:
                attempt = await try_direct_pdf(
                    page,
                    ctx,
                    norm_url,
                    dest_for_idx,
                    stage="si",
                    allow_navigation=True,
                    main_pdf_path=main_pdf_path,
                    cfg=cfg,
                    auto_mode=auto_mode,
                    event_bus=event_bus,
                    ref=ref,
                )
        else:
            attempt = await try_direct_pdf(
                page,
                ctx,
                norm_url,
                dest_for_idx,
                stage="si",
                allow_navigation=True,
                main_pdf_path=main_pdf_path,
                cfg=cfg,
                auto_mode=auto_mode,
                event_bus=event_bus,
                ref=ref,
            )

        last_attempt = attempt
        if attempt["state"] != STATUS_DOWNLOADED:
            continue

        saved_path = Path(attempt.get("asset_path") or attempt.get("path") or dest_for_idx)
        if not saved_path.is_file():
            continue

        try:
            digest = file_sha256(saved_path)
        except Exception:
            digest = ""

        if digest and digest in seen_hashes:
            # Duplicate of main PDF or previously captured SI file -> reject
            try:
                saved_path.unlink()
            except OSError:
                pass
            _emit(event_bus, "si", "si_dedup", "rejected_duplicate", norm_url, saved_path.name, ref=ref)
            continue

        if digest:
            seen_hashes.add(digest)
        saved_files.append(saved_path)
        total_kb += int(attempt.get("size_kb") or max(1, saved_path.stat().st_size // 1024))

    if saved_files:
        if len(saved_files) == 1:
            p = saved_files[0]
            if p.suffix.lower() == ".pdf":
                si_status = f"downloaded ({total_kb} KB)"
            else:
                si_status = f"non_pdf_asset_saved ({p.suffix.lower()}, {total_kb} KB)"
        else:
            si_status = f"downloaded ({len(saved_files)} files, {total_kb} KB)"
        return {
            "state": STATUS_DOWNLOADED,
            "reason": "multi_si_downloaded" if len(saved_files) > 1 else last_attempt.get("reason", "downloaded"),
            "size_kb": total_kb,
            "files": [str(p) for p in saved_files],
            "si_status": si_status,
        }

    return {
        "state": last_attempt.get("state", STATUS_FAILED),
        "reason": last_attempt.get("reason", "no_si_candidate_downloaded"),
        "size_kb": 0,
        "files": [],
        "auto_retry_page": last_attempt.get("auto_retry_page"),
    }


__all__ = [
    "GENERIC_POPUP_TIMEOUT_MS",
    "JS_FIND_PDF_LINKS",
    "MAX_SI_FILES_DEFAULT",
    "SI_CURRENT_PAGE_CLICK_TIMEOUT_MS",
    "capture_multi_si_files",
    "collect_anchor_records",
    "collect_candidate_urls",
    "collect_meta_pdf_urls",
    "ensure_landing_page_for_si",
    "expand_si_disclosures",
    "extract_meta_pdf_urls_from_html",
    "extract_si_links_from_html",
    "get_si_links",
    "is_probable_si_anchor",
    "mark_current_page_si_anchor",
    "next_si_asset_path",
    "prioritized_browser_navigation_candidates",
    "si_link_score",
    "try_click_pdf",
    "try_current_page_si_pdf_click",
]
