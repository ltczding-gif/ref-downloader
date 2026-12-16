"""Page-scoped PDF/SI network capture, CDP body capture, viewer extraction, and atomic .part validation."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request

from ref_downloader.browser.barriers import (
    ManualInterventionRequired,
    handle_access_barrier,
    inspect_access_barrier,
)
from ref_downloader.config import Config, InstitutionConfig
from ref_downloader.network import make_async_httpx_client, make_urllib_opener
from ref_downloader.publishers.urls import (
    KNOWN_ASSET_EXTENSIONS,
    VIEWER_DOWNLOAD_SELECTORS,
    content_disposition_asset_ext,
    content_type_to_asset_ext,
    is_blocked_pdf_response_url,
    is_http_url,
    is_probable_pdf_source_url,
    lower_unquoted,
    normalize_href,
    rsc_articlepdf_url_from_landing,
    unique_preserve_order,
    url_asset_extension,
)
from ref_downloader.state import (
    STATUS_DOWNLOADED,
    STATUS_FAILED,
    STATUS_MANUAL,
    cleanup_part_file,
    finalize_part_file,
    part_path_for,
)

NAV_TIMEOUT_MS = int(os.environ.get("REF_DOWNLOADER_NAV_TIMEOUT_MS", "5000"))
DL_TIMEOUT_MS = int(os.environ.get("REF_DOWNLOADER_DL_TIMEOUT_MS", "10000"))
RESPONSE_BODY_TIMEOUT_MS = 8_000
PDF_JS_FETCH_TIMEOUT_MS = 20_000
ACS_MAIN_PDF_JS_FETCH_TIMEOUT_MS = 60_000
RSC_ARTICLEPDF_REQUEST_TIMEOUT_MS = 60_000
SI_PDF_REQUEST_TIMEOUT_MS = int(os.environ.get("REF_DOWNLOADER_SI_PDF_TIMEOUT_MS", "60000"))
DIRECT_CAPTURE_WAIT_CYCLES_DEFAULT = 15

ASSET_REQUEST_TIMEOUT_MS = int(os.environ.get("REF_DOWNLOADER_ASSET_TIMEOUT_MS", "180000"))
ASSET_SOCKET_TIMEOUT_MS = int(os.environ.get("REF_DOWNLOADER_ASSET_SOCKET_TIMEOUT_MS", "15000"))
ASSET_STALL_TIMEOUT_MS = int(os.environ.get("REF_DOWNLOADER_ASSET_STALL_TIMEOUT_MS", "30000"))
ASSET_PROGRESS_BYTES = int(os.environ.get("REF_DOWNLOADER_ASSET_PROGRESS_BYTES", str(5 * 1024 * 1024)))
ELSEVIER_ASSET_REQUEST_TIMEOUT_MS = 20_000

BINARY_ASSET_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/125.0.0.0 Safari/537.36 Edg/125.0.0.0"
)

SESSION_CLOSED_TOKENS: tuple[str, ...] = (
    "target page, context or browser has been closed",
    "target closed",
    "protocol error (target.createtarget",
    "browsercontext.new_page: target page, context or browser has",
    "browsercontext.new_page: protocol error (target.createtarget",
    "page.goto: target page, context or browser has been closed",
    "page.wait_for_timeout: target page, context or browser has been closed",
)

SI_HEADER_LINE_RE = re.compile(
    r"(?im)^\s*(?:supporting\s+information|supplementary\s+information|"
    r"supplementary\s+materials?|supporting\s+materials?|"
    r"electronic\s+supplementary\s+(?:material|information)|"
    r"supplementary\s+note\s+1|supplementary\s+figures?)\b"
)

JS_FETCH_PAGE_PDF = """
async (url) => {
    try {
        const resp = await fetch(url, {credentials: 'include'});
        if (!resp.ok) return null;
        const ct = resp.headers.get('content-type') || '';
        const buf = await resp.arrayBuffer();
        if (buf.byteLength < 5000) return null;
        const bytes = new Uint8Array(buf);
        const startsPdf = bytes.length >= 5
            && bytes[0] === 0x25
            && bytes[1] === 0x50
            && bytes[2] === 0x44
            && bytes[3] === 0x46
            && bytes[4] === 0x2D;
        if (!ct.toLowerCase().includes('pdf') && !startsPdf) return null;
        let binary = '';
        const chunk = 8192;
        for (let i = 0; i < bytes.length; i += chunk) {
            binary += String.fromCharCode.apply(null, bytes.subarray(i, Math.min(i + chunk, bytes.length)));
        }
        return btoa(binary);
    } catch(e) { return null; }
}
"""


def make_attempt(
    state: str,
    reason: str = "",
    size_kb: Optional[int] = None,
    **extra: Any,
) -> dict[str, Any]:
    attempt: dict[str, Any] = {"state": state, "reason": reason, "size_kb": size_kb}
    attempt.update(extra)
    return attempt


def is_session_closed_error(exc_or_msg: Any) -> bool:
    lowered = lower_unquoted(str(exc_or_msg))
    return any(token in lowered for token in SESSION_CLOSED_TOKENS)


def is_retryable_navigation_error(message: str) -> bool:
    return any(
        token in message
        for token in (
            "ERR_CONNECTION_CLOSED",
            "ERR_CONNECTION_RESET",
            "ERR_CONNECTION_TIMED_OUT",
            "ERR_NETWORK_CHANGED",
        )
    )


def can_continue_after_navigation_error(message: str, page_url: str) -> bool:
    if not page_url or page_url == "about:blank" or page_url.startswith("chrome-error:"):
        return False
    return "ERR_ABORTED" in message or "Timeout" in message


def is_elsevier_ars_asset_url(url: str) -> bool:
    return "ars.els-cdn.com/content/image/" in lower_unquoted(url)


def pdf_js_fetch_timeout_ms(url: str, stage: str) -> int:
    lowered = lower_unquoted(url)
    if stage == "si" or "beilstein" in lowered:
        return max(PDF_JS_FETCH_TIMEOUT_MS, SI_PDF_REQUEST_TIMEOUT_MS)
    if stage == "main_pdf" and "pubs.acs.org/doi/pdf/" in lowered:
        return ACS_MAIN_PDF_JS_FETCH_TIMEOUT_MS
    return PDF_JS_FETCH_TIMEOUT_MS


def direct_pdf_request_timeout_ms(
    url: str,
    stage: str,
    default_ms: int,
    *,
    cfg: Optional[Config] = None,
) -> int:
    lowered = lower_unquoted(url)
    cfg_ms = int(cfg.network.request_timeout_s * 1000) if cfg is not None else 0
    base_ms = max(default_ms, cfg_ms)
    if stage == "si" or "beilstein" in lowered:
        return max(base_ms, SI_PDF_REQUEST_TIMEOUT_MS)
    if stage == "main_pdf" and "pubs.rsc.org/en/content/articlepdf/" in lowered:
        return max(base_ms, RSC_ARTICLEPDF_REQUEST_TIMEOUT_MS)
    return base_ms


def asset_request_timeout_ms(url: str, default_ms: int) -> int:
    if is_elsevier_ars_asset_url(url):
        return max(default_ms, ELSEVIER_ASSET_REQUEST_TIMEOUT_MS)
    return default_ms


def direct_capture_wait_cycles(url: str, stage: str) -> int:
    lowered = lower_unquoted(url)
    if stage == "si" and "downloadsupplement" in lowered:
        return 60
    if "dl.acm.org" in lowered:
        return 150
    if "pdf.sciencedirectassets.com" in lowered or "main.pdf" in lowered:
        return 25
    return DIRECT_CAPTURE_WAIT_CYCLES_DEFAULT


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


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _extract_auth_titles(institution_cfg: Optional[Config | InstitutionConfig]) -> list[str]:
    if institution_cfg is None:
        return []
    if isinstance(institution_cfg, InstitutionConfig):
        return [t for t in institution_cfg.auth_page_titles if t]
    inst = getattr(institution_cfg, "institution", None)
    if isinstance(inst, InstitutionConfig):
        return [t for t in inst.auth_page_titles if t]
    return []


def body_looks_like_html(
    body: bytes,
    institution_cfg: Optional[Config | InstitutionConfig] = None,
) -> bool:
    head = body[:2048].decode("utf-8", errors="ignore").lower()
    if "<html" in head or "<!doctype" in head:
        return True
    for title_pat in _extract_auth_titles(institution_cfg):
        if title_pat.lower() in head:
            return True
    return False


def _find_sibling_main_pdf(path: Path) -> Optional[Path]:
    stem = path.stem
    # Strip trailing `.part` stem if validating a .part file
    if path.suffix.lower() == ".part" and stem.lower().endswith(".pdf"):
        stem = Path(stem).stem
    match = re.match(r"^(.+)_SI(?:_\d+)?$", stem)
    if not match:
        return None
    base_stem = match.group(1)
    candidates = [
        path.with_name(f"{base_stem}.pdf"),
        path.parent.parent / "main" / f"{base_stem}.pdf",
        path.parent.parent / f"{base_stem}.pdf",
    ]
    for cand in candidates:
        if cand.is_file() and cand != path:
            return cand
    return None


def looks_like_valid_pdf(
    path: Path,
    stage: str = "main_pdf",
    *,
    main_pdf_path: Optional[Path] = None,
    institution_cfg: Optional[Config | InstitutionConfig] = None,
) -> tuple[bool, str]:
    """Validate PDF bytes, PyMuPDF structure (both main and SI), and SHA256 dedup."""
    if not path.exists():
        return False, "file_missing"

    size = path.stat().st_size
    if size < 5000:
        return False, "too_small"

    with open(path, "rb") as f:
        head = f.read(4096)
        tail_size = min(4096, size)
        f.seek(max(size - tail_size, 0))
        tail = f.read(tail_size)

    if b"%PDF-" not in head[:64]:
        return False, "missing_pdf_header"
    if b"%%EOF" not in tail:
        return False, "missing_eof"

    upper_head = head.upper()
    if stage != "si" and b"SUPPLEMENT" in upper_head and size < 300 * 1024:
        return False, "supplementary_detected"

    decoded = head.decode("utf-8", errors="ignore").lower()
    if "<html" in decoded or "<!doctype" in decoded:
        return False, "html_instead_of_pdf"

    # P1 FIX: Check SHA256 against main PDF when validating SI
    if stage == "si":
        ref_main = main_pdf_path if (main_pdf_path is not None and main_pdf_path.is_file()) else _find_sibling_main_pdf(path)
        if ref_main is not None and ref_main.is_file():
            try:
                if ref_main.stat().st_size == size and file_sha256(path) == file_sha256(ref_main):
                    return False, "duplicate_of_main_pdf"
            except Exception:
                pass
    else:
        sibling_si = path.with_name(f"{path.stem}_SI.pdf")
        try:
            if sibling_si.exists() and sibling_si.stat().st_size == size:
                if file_sha256(path) == file_sha256(sibling_si):
                    return False, "duplicate_of_si_pdf"
        except Exception:
            pass

    # P1 FIX: Run PyMuPDF structural check for BOTH main_pdf and si!
    page_count = 0
    p1_raw = ""
    p2_raw = ""
    try:
        import fitz  # PyMuPDF

        with fitz.open(path) as doc:
            page_count = doc.page_count
            if page_count <= 0:
                return False, "empty_pdf_pages"
            p1_raw = doc[0].get_text("text") or ""
            p2_raw = (doc[1].get_text("text") or "") if page_count > 1 else ""
    except ImportError:
        page_count = 0
    except Exception:
        return False, "corrupt_pdf_document"

    if page_count > 0:
        p1_lower = p1_raw.lower()
        # Preserve legitimate publisher promo/ad rejection rules
        if "wileychem" in p1_lower or "微信公众号" in p1_raw or "扫描二维码" in p1_raw:
            return False, "promo_or_stub_pdf"

        if stage != "si":
            if page_count == 1 and size < 250 * 1024:
                has_article_signals = any(
                    tok in p1_lower
                    for tok in ("abstract", "introduction", "references", "doi:", "10.")
                )
                if not has_article_signals:
                    return False, "promo_or_stub_pdf"

            p1_head = p1_raw[:1200]
            p1_head_lower = p1_head.lower()
            p1_meta_lower = p1_raw[:2500].lower()
            is_acs_main_badge = (
                ("article recommendations" in p1_meta_lower and "read online" in p1_meta_lower)
                or ("cite this:" in p1_meta_lower and "abstract:" in p1_meta_lower)
            )
            if not is_acs_main_badge:
                if (
                    "supporting information for" in p1_head_lower
                    or "supplementary information for" in p1_head_lower
                    or "supplementary material for" in p1_head_lower
                    or SI_HEADER_LINE_RE.search(p1_head)
                ):
                    return False, "si_captured_as_main"

                if len(p1_raw.strip()) < 40 and p2_raw:
                    if SI_HEADER_LINE_RE.search(p2_raw[:1000]):
                        return False, "si_captured_as_main"

    return True, "ok"


def save_pdf_bytes_atomically(
    data: bytes,
    dest: Path,
    stage: str,
    *,
    main_pdf_path: Optional[Path] = None,
    institution_cfg: Optional[Config | InstitutionConfig] = None,
) -> tuple[bool, str]:
    """Write *data* to ``<dest>.part``, validate PDF, and atomically move to *dest*."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = part_path_for(dest)
    try:
        with open(part, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        ok, reason = looks_like_valid_pdf(
            part,
            stage,
            main_pdf_path=main_pdf_path,
            institution_cfg=institution_cfg,
        )
        if not ok:
            cleanup_part_file(part)
            return False, reason
        finalize_part_file(part, dest)
        return True, "ok"
    except Exception:
        cleanup_part_file(part)
        raise


async def save_download(
    dl: Any,
    dest: Path,
    stage: str,
    *,
    main_pdf_path: Optional[Path] = None,
    institution_cfg: Optional[Config | InstitutionConfig] = None,
) -> dict[str, Any]:
    tmp = await dl.path()
    if not tmp:
        return make_attempt(STATUS_FAILED, "download_path_missing")
    part = part_path_for(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copy2(tmp, part)
        ok, reason = looks_like_valid_pdf(
            part,
            stage,
            main_pdf_path=main_pdf_path,
            institution_cfg=institution_cfg,
        )
        if not ok:
            cleanup_part_file(part)
            return make_attempt(STATUS_FAILED, reason)
        finalize_part_file(part, dest)
        return make_attempt(STATUS_DOWNLOADED, "downloaded", dest.stat().st_size // 1024, path=str(dest))
    except Exception as exc:
        cleanup_part_file(part)
        return make_attempt(STATUS_FAILED, f"download_save_error:{str(exc)[:80]}")


def _replace_dest_ext(dest: Path, new_ext: str, known_current_ext: str = "") -> Path:
    """Replace a known asset suffix on *dest* without truncating dots inside the filename stem."""
    if not new_ext:
        return dest
    if not new_ext.startswith("."):
        new_ext = f".{new_ext}"
    name = dest.name
    if known_current_ext and name.lower().endswith(known_current_ext.lower()):
        base_name = name[: -len(known_current_ext)]
    elif dest.suffix.lower() in KNOWN_ASSET_EXTENSIONS or dest.suffix.lower() == ".bin":
        base_name = name[: -len(dest.suffix)]
    else:
        base_name = name
    return dest.with_name(f"{base_name}{new_ext}")


def _download_suggested_ext(dl: Any) -> str:
    raw = getattr(dl, "suggested_filename", "")
    name = raw() if callable(raw) else str(raw or "")
    ext = Path(name).suffix.lower() if name else ""
    return ext if ext in KNOWN_ASSET_EXTENSIONS else ""


async def save_asset_download(
    dl: Any,
    dest: Path,
    stage: str,
    ext: str,
    *,
    institution_cfg: Optional[Config | InstitutionConfig] = None,
) -> dict[str, Any]:
    tmp = await dl.path()
    if not tmp:
        return make_attempt(STATUS_FAILED, "download_path_missing")
    suggested_ext = _download_suggested_ext(dl)
    if suggested_ext and (
        ext == ".bin"
        or ext not in KNOWN_ASSET_EXTENSIONS
        or (stage == "si" and ext == ".pdf" and suggested_ext != ".pdf")
    ):
        dest = _replace_dest_ext(dest, suggested_ext, ext)
        ext = suggested_ext
    part = part_path_for(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copy2(tmp, part)
        with part.open("rb") as f:
            head = f.read(2048)
        if part.stat().st_size <= 0 or body_looks_like_html(head, institution_cfg):
            cleanup_part_file(part)
            return make_attempt(STATUS_FAILED, "download_not_asset")
        if ext.lower() == ".pdf":
            ok, reason = looks_like_valid_pdf(part, stage, institution_cfg=institution_cfg)
            if not ok:
                cleanup_part_file(part)
                return make_attempt(STATUS_FAILED, reason)
        finalize_part_file(part, dest)
        kb = max(1, dest.stat().st_size // 1024)
        return {
            "state": STATUS_DOWNLOADED,
            "reason": "non_pdf_asset_saved" if ext.lower() != ".pdf" else "downloaded",
            "size_kb": kb,
            "asset_ext": ext,
            "asset_path": str(dest),
            "path": str(dest),
        }
    except Exception as exc:
        cleanup_part_file(part)
        return make_attempt(STATUS_FAILED, f"asset_save_error:{str(exc)[:80]}")


async def response_body_with_timeout(resp: Any, timeout_ms: int = RESPONSE_BODY_TIMEOUT_MS) -> bytes:
    return await asyncio.wait_for(resp.body(), timeout=timeout_ms / 1000.0)


def response_header(headers: dict[str, Any], name: str) -> str:
    target = name.lower()
    for key, value in (headers or {}).items():
        if str(key).lower() == target:
            return str(value or "")
    return ""


def response_content_type(headers: dict[str, Any]) -> str:
    return response_header(headers, "content-type")


def cdp_response_is_pdf_candidate(url: str, headers: dict[str, Any], stage: str = "") -> bool:
    if is_blocked_pdf_response_url(url, stage):
        return False
    ct = response_content_type(headers)
    return "pdf" in ct.lower() or is_probable_pdf_source_url(url)


async def start_cdp_pdf_capture(
    ctx: Any,
    page: Any,
    stage: str,
    hint_url: str = "",
    *,
    event_bus: Any = None,
    ref: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    capture: dict[str, Any] = {"client": None, "requests": {}}
    try:
        client = await ctx.new_cdp_session(page)
        await client.send(
            "Network.enable",
            {
                "maxTotalBufferSize": 100 * 1024 * 1024,
                "maxResourceBufferSize": 50 * 1024 * 1024,
            },
        )
    except Exception as exc:
        _emit(event_bus, stage, "cdp_capture", STATUS_FAILED, hint_url, str(exc)[:120], ref=ref)
        return capture

    capture["client"] = client

    def on_response(params: dict[str, Any]) -> None:
        try:
            request_id = params.get("requestId")
            response = params.get("response") or {}
            url = response.get("url") or ""
            headers = response.get("headers") or {}
            if not request_id or not cdp_response_is_pdf_candidate(url, headers, stage):
                return
            ct = response_content_type(headers)
            capture["requests"][request_id] = {
                "url": url,
                "content_type": ct,
                "finished": False,
                "failed": False,
            }
            _emit(event_bus, stage, "cdp_response", "candidate", url, ct[:80], ref=ref)
        except Exception:
            pass

    def on_finished(params: dict[str, Any]) -> None:
        request = capture["requests"].get(params.get("requestId"))
        if request is not None:
            request["finished"] = True

    def on_failed(params: dict[str, Any]) -> None:
        request = capture["requests"].get(params.get("requestId"))
        if request is not None:
            request["failed"] = True
            request["error_text"] = params.get("errorText") or ""

    client.on("Network.responseReceived", on_response)
    client.on("Network.loadingFinished", on_finished)
    client.on("Network.loadingFailed", on_failed)
    return capture


async def save_from_cdp_pdf_capture(
    capture: dict[str, Any],
    dest: Path,
    stage: str,
    wait_ms: int = 0,
    *,
    main_pdf_path: Optional[Path] = None,
    institution_cfg: Optional[Config | InstitutionConfig] = None,
    event_bus: Any = None,
    ref: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """P0 FIX: Poll until *deadline* when ``requests`` is empty OR ``pending > 0``."""
    client = capture.get("client")
    requests = capture.get("requests")
    if not client or requests is None:
        return make_attempt(STATUS_FAILED, "cdp_no_pdf_candidate")

    deadline = time.monotonic() + max(0.0, wait_ms / 1000.0)
    pending = 0
    while True:
        for request_id, item in list(requests.items()):
            if item.get("saved") or item.get("failed") or not item.get("finished"):
                continue
            url = item.get("url") or ""
            try:
                body_info = await client.send("Network.getResponseBody", {"requestId": request_id})
            except Exception as exc:
                _emit(event_bus, stage, "cdp_getResponseBody", STATUS_FAILED, url, str(exc)[:120], ref=ref)
                item["saved"] = True
                continue

            raw_body = body_info.get("body") or ""
            try:
                if body_info.get("base64Encoded"):
                    data = base64.b64decode(raw_body)
                else:
                    data = raw_body.encode("utf-8", errors="ignore")
            except Exception as exc:
                _emit(event_bus, stage, "cdp_response_body", STATUS_FAILED, url, str(exc)[:120], ref=ref)
                item["saved"] = True
                continue

            if not data or len(data) <= 5000:
                _emit(event_bus, stage, "cdp_response_body", STATUS_FAILED, url, "too_small", ref=ref)
                item["saved"] = True
                continue

            ok, reason = save_pdf_bytes_atomically(
                data,
                dest,
                stage,
                main_pdf_path=main_pdf_path,
                institution_cfg=institution_cfg,
            )
            if ok:
                kb = len(data) // 1024
                _emit(event_bus, stage, "cdp_response_body", STATUS_DOWNLOADED, url, f"{kb} KB", ref=ref)
                return make_attempt(STATUS_DOWNLOADED, "cdp_response_body", kb, path=str(dest))

            _emit(event_bus, stage, "cdp_response_body", STATUS_FAILED, url, reason, ref=ref)
            item["saved"] = True

        pending = sum(1 for item in requests.values() if not item.get("finished") and not item.get("failed"))
        # Only break early if at least one candidate was observed AND all candidates finished/failed
        if (bool(requests) and pending == 0) or time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.15)

    if not requests:
        return make_attempt(STATUS_FAILED, "cdp_no_pdf_candidate")
    if pending:
        _emit(event_bus, stage, "cdp_capture", "pending", "", f"{pending} candidate response(s) not finished", ref=ref)
    return make_attempt(STATUS_FAILED, "cdp_no_pdf_body")


async def stop_cdp_pdf_capture(
    capture: Optional[dict[str, Any]],
    stage: str,
    *,
    event_bus: Any = None,
    ref: Optional[dict[str, Any]] = None,
) -> None:
    if not capture:
        return
    client = capture.get("client")
    if not client:
        return
    try:
        await client.detach()
    except Exception as exc:
        _emit(event_bus, stage, "cdp_capture", "detach_failed", "", str(exc)[:120], ref=ref)


async def maybe_wait_for_viewer_settle(
    page: Any,
    stage: str,
    reason: str = "",
    *,
    event_bus: Any = None,
    ref: Optional[dict[str, Any]] = None,
) -> None:
    lowered = (getattr(page, "url", "") or "").lower()
    if "science.org" in lowered and "downloadsupplement" in lowered:
        detail = reason or "science_downloadSupplement"
    elif "wiley.com" in lowered and "downloadsupplement" in lowered:
        detail = reason or "wiley_downloadSupplement"
    else:
        return

    _emit(event_bus, stage, "viewer_settle", "start", page.url, detail, ref=ref)
    for state in ("domcontentloaded", "load", "networkidle"):
        try:
            await page.wait_for_load_state(state, timeout=5_000)
        except Exception:
            continue
    await page.wait_for_timeout(500)
    _emit(event_bus, stage, "viewer_settle", "ready", page.url, detail, ref=ref)


async def inspect_pdf_surface(page: Any) -> dict[str, Any]:
    cur_url = getattr(page, "url", "") or ""
    current_url_pdf_like = is_probable_pdf_source_url(cur_url)
    try:
        data = await page.evaluate(
            """() => ({
                title: document.title || '',
                bodyText: (document.body && document.body.innerText || '').slice(0, 2000),
                iframeSrcs: Array.from(document.querySelectorAll('iframe[src]')).map((n) => n.src || ''),
                embedSrcs: Array.from(document.querySelectorAll('embed[src]')).map((n) => n.src || ''),
                objectData: Array.from(document.querySelectorAll('object[data]')).map((n) => n.data || ''),
                anchorHrefs: Array.from(document.querySelectorAll('a[href]')).map((n) => n.href || '').slice(0, 300),
            })"""
        )
    except Exception:
        data = {}

    if not isinstance(data, dict):
        data = {}
    title = (data.get("title") or "").strip()
    embedded_urls: list[str] = []
    for key in ("iframeSrcs", "embedSrcs", "objectData"):
        value = data.get(key) or []
        if isinstance(value, list):
            embedded_urls.extend([u for u in value if isinstance(u, str)])
    anchor_urls = data.get("anchorHrefs") or []
    if not isinstance(anchor_urls, list):
        anchor_urls = []

    source_urls = unique_preserve_order([u for u in embedded_urls if is_probable_pdf_source_url(u)])
    anchor_pdf_urls = unique_preserve_order(
        [u for u in anchor_urls if isinstance(u, str) and is_probable_pdf_source_url(u)]
    )

    has_download_control = False
    for sel in VIEWER_DOWNLOAD_SELECTORS:
        try:
            locator = page.locator(sel).first
            if await locator.count() > 0 and await locator.is_visible():
                has_download_control = True
                break
        except Exception:
            continue

    viewerish = current_url_pdf_like or bool(source_urls)
    return {
        "current_url_pdf_like": current_url_pdf_like,
        "source_urls": source_urls,
        "anchor_pdf_urls": anchor_pdf_urls,
        "has_download_control": has_download_control,
        "viewerish": viewerish,
        "title": title,
    }


async def fetch_pdf_via_page_context(
    page: Any,
    url: str,
    dest: Path,
    stage: str,
    source: str,
    *,
    main_pdf_path: Optional[Path] = None,
    institution_cfg: Optional[Config | InstitutionConfig] = None,
    event_bus: Any = None,
    ref: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    _emit(event_bus, stage, source, "start", url, "page_context_fetch", ref=ref)
    timeout_ms = pdf_js_fetch_timeout_ms(url, stage)
    try:
        pdf_b64 = await asyncio.wait_for(
            page.evaluate(JS_FETCH_PAGE_PDF, url),
            timeout=timeout_ms / 1000.0,
        )
    except asyncio.TimeoutError:
        _emit(event_bus, stage, source, STATUS_FAILED, url, f"js_fetch_timeout_ms={timeout_ms}", ref=ref)
        return make_attempt(STATUS_FAILED, "page_context_fetch_timeout")
    except Exception as exc:
        _emit(event_bus, stage, source, STATUS_FAILED, url, str(exc)[:120], ref=ref)
        return make_attempt(STATUS_FAILED, "page_context_fetch_exception")

    if not pdf_b64:
        _emit(event_bus, stage, source, STATUS_FAILED, url, "empty_or_not_pdf", ref=ref)
        return make_attempt(STATUS_FAILED, "page_context_fetch_empty")

    data = base64.b64decode(pdf_b64)
    ok, reason = save_pdf_bytes_atomically(
        data,
        dest,
        stage,
        main_pdf_path=main_pdf_path,
        institution_cfg=institution_cfg,
    )
    if not ok:
        _emit(event_bus, stage, source, STATUS_FAILED, url, reason, ref=ref)
        return make_attempt(STATUS_FAILED, reason)

    kb = len(data) // 1024
    _emit(event_bus, stage, source, STATUS_DOWNLOADED, url, f"{kb} KB", ref=ref)
    return make_attempt(STATUS_DOWNLOADED, "page_context_fetch", kb, path=str(dest))


async def fetch_pdf_from_viewer(
    page: Any,
    ctx: Any,
    dest: Path,
    stage: str,
    *,
    main_pdf_path: Optional[Path] = None,
    cfg: Optional[Config] = None,
    event_bus: Any = None,
    ref: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    cur_url = getattr(page, "url", "") or ""
    surface = await inspect_pdf_surface(page)
    if not surface["viewerish"]:
        return make_attempt(STATUS_FAILED, "viewer_not_pdf_like")

    barrier = await inspect_access_barrier(page, stage=stage, cfg=cfg)
    if barrier:
        _emit(event_bus, stage, "viewer_fetch_barrier", STATUS_MANUAL, barrier["url"], barrier["reason"], ref=ref)
        return make_attempt(STATUS_MANUAL, barrier["reason"])

    _emit(event_bus, stage, "viewer_fetch", "start", cur_url, "", ref=ref)
    download_obj = None
    download_body: Optional[bytes] = None

    def on_download(dl: Any) -> None:
        nonlocal download_obj
        if download_obj is None:
            download_obj = dl

    async def on_response(resp: Any) -> None:
        nonlocal download_body
        if download_body is not None:
            return
        try:
            if is_blocked_pdf_response_url(getattr(resp, "url", ""), stage):
                return
            ct = resp.headers.get("content-type", "")
            if "pdf" in ct.lower() and resp.ok:
                body = await resp.body()
                if body and len(body) > 5000:
                    download_body = body
        except Exception:
            pass

    page.on("download", on_download)
    page.on("response", on_response)
    try:
        def save_pdf_bytes(data: bytes, source: str) -> dict[str, Any]:
            ok, reason = save_pdf_bytes_atomically(
                data,
                dest,
                stage,
                main_pdf_path=main_pdf_path,
                institution_cfg=cfg,
            )
            if not ok:
                _emit(event_bus, stage, source, STATUS_FAILED, cur_url, reason, ref=ref)
                return make_attempt(STATUS_FAILED, reason)
            kb = len(data) // 1024
            return make_attempt(STATUS_DOWNLOADED, source, kb, path=str(dest))

        async def save_via_ctx_request(url: str, source: str) -> dict[str, Any]:
            try:
                req_timeout = direct_pdf_request_timeout_ms(url, stage, DL_TIMEOUT_MS, cfg=cfg)
                resp = await ctx.request.get(url, timeout=req_timeout, max_redirects=5)
                ct = resp.headers.get("content-type", "")
                _emit(event_bus, stage, source, f"http_{resp.status}", url, ct[:80], ref=ref)
                if not resp.ok:
                    return make_attempt(STATUS_FAILED, "viewer_ctx_request_failed")
                if "pdf" not in ct.lower() and not is_probable_pdf_source_url(url):
                    return make_attempt(STATUS_FAILED, "viewer_ctx_request_not_pdf")
                body = await resp.body()
                if not body or len(body) <= 5000:
                    return make_attempt(STATUS_FAILED, "viewer_ctx_request_too_small")
                saved = save_pdf_bytes(body, source)
                if saved["state"] == STATUS_DOWNLOADED:
                    _emit(event_bus, stage, source, STATUS_DOWNLOADED, url, f"{saved['size_kb']} KB", ref=ref)
                return saved
            except Exception as exc:
                _emit(event_bus, stage, source, STATUS_FAILED, url, str(exc)[:120], ref=ref)
                return make_attempt(STATUS_FAILED, "viewer_ctx_request_exception")

        if surface["current_url_pdf_like"] and not is_blocked_pdf_response_url(cur_url, stage):
            saved = await save_via_ctx_request(cur_url, "viewer_ctx_request")
            if saved["state"] == STATUS_DOWNLOADED:
                return saved

            timeout_ms = pdf_js_fetch_timeout_ms(cur_url, stage)
            pdf_b64: Optional[str] = None
            try:
                pdf_b64 = await asyncio.wait_for(
                    page.evaluate(JS_FETCH_PAGE_PDF, cur_url),
                    timeout=timeout_ms / 1000.0,
                )
            except asyncio.TimeoutError:
                _emit(event_bus, stage, "viewer_fetch", STATUS_FAILED, cur_url, f"js_fetch_timeout_ms={timeout_ms}", ref=ref)
            except Exception as exc:
                msg = str(exc)
                if "Execution context was destroyed" in msg:
                    _emit(event_bus, stage, "viewer_fetch", "science_viewer_navigation_race", cur_url, msg[:120], ref=ref)
                    await maybe_wait_for_viewer_settle(page, stage, "retry_after_navigation_race", event_bus=event_bus, ref=ref)
                    cur_url = page.url
                    timeout_ms = pdf_js_fetch_timeout_ms(cur_url, stage)
                    try:
                        pdf_b64 = await asyncio.wait_for(
                            page.evaluate(JS_FETCH_PAGE_PDF, cur_url),
                            timeout=timeout_ms / 1000.0,
                        )
                    except Exception as retry_e:
                        _emit(event_bus, stage, "viewer_fetch_retry", STATUS_FAILED, cur_url, str(retry_e)[:120], ref=ref)
                else:
                    _emit(event_bus, stage, "viewer_fetch", STATUS_FAILED, cur_url, msg[:120], ref=ref)

            if pdf_b64:
                data = base64.b64decode(pdf_b64)
                saved = save_pdf_bytes(data, "viewer_fetch")
                if saved["state"] == STATUS_DOWNLOADED:
                    _emit(event_bus, stage, "viewer_fetch", STATUS_DOWNLOADED, cur_url, f"{saved['size_kb']} KB", ref=ref)
                    return saved
                return saved

        for source_url in unique_preserve_order(surface["source_urls"] + surface.get("anchor_pdf_urls", [])):
            if source_url == cur_url or is_blocked_pdf_response_url(source_url, stage):
                continue
            saved = await save_via_ctx_request(source_url, "viewer_source_ctx_request")
            if saved["state"] == STATUS_DOWNLOADED:
                return saved
            timeout_ms = pdf_js_fetch_timeout_ms(source_url, stage)
            try:
                source_b64 = await asyncio.wait_for(
                    page.evaluate(JS_FETCH_PAGE_PDF, source_url),
                    timeout=timeout_ms / 1000.0,
                )
            except Exception as exc:
                _emit(event_bus, stage, "viewer_source_fetch", STATUS_FAILED, source_url, str(exc)[:120], ref=ref)
                continue
            if not source_b64:
                continue
            data = base64.b64decode(source_b64)
            saved = save_pdf_bytes(data, "viewer_source_fetch")
            if saved["state"] == STATUS_DOWNLOADED:
                _emit(event_bus, stage, "viewer_source_fetch", STATUS_DOWNLOADED, source_url, f"{saved['size_kb']} KB", ref=ref)
                return saved

        for sel in VIEWER_DOWNLOAD_SELECTORS:
            try:
                locator = page.locator(sel).first
                if await locator.count() == 0 or not await locator.is_visible():
                    continue
                if stage == "main_pdf":
                    href_attr = await locator.get_attribute("href")
                    if href_attr:
                        resolved_href = normalize_href(page.url, href_attr) or href_attr
                        if is_blocked_pdf_response_url(resolved_href, stage):
                            continue
                _emit(event_bus, stage, "viewer_download_click", "clicked", page.url, sel, ref=ref)
                await locator.click(timeout=2_000)
                for _ in range(20):
                    if download_obj or download_body:
                        break
                    await page.wait_for_timeout(200)

                if download_obj:
                    saved = await save_download(
                        download_obj,
                        dest,
                        stage,
                        main_pdf_path=main_pdf_path,
                        institution_cfg=cfg,
                    )
                    if saved["state"] == STATUS_DOWNLOADED:
                        _emit(event_bus, stage, "viewer_download_click", STATUS_DOWNLOADED, page.url, f"{saved['size_kb']} KB", ref=ref)
                        return saved

                if download_body and len(download_body) > 5000:
                    saved = save_pdf_bytes(download_body, "viewer_download_click")
                    if saved["state"] == STATUS_DOWNLOADED:
                        _emit(event_bus, stage, "viewer_download_click", STATUS_DOWNLOADED, page.url, f"{saved['size_kb']} KB", ref=ref)
                        return saved
            except Exception as exc:
                _emit(event_bus, stage, "viewer_download_click", STATUS_FAILED, page.url, f"{sel}: {str(exc)[:80]}", ref=ref)

        return make_attempt(STATUS_MANUAL, "viewer_capture_failed")
    finally:
        try:
            page.remove_listener("download", on_download)
            page.remove_listener("response", on_response)
        except Exception:
            pass


async def close_page_quietly(page: Any) -> None:
    if not page:
        return
    try:
        if not page.is_closed():
            ctx = getattr(page, "context", None)
            if ctx is not None:
                open_pages = [p for p in ctx.pages if not p.is_closed()]
                if len(open_pages) <= 1:
                    try:
                        await ctx.new_page()
                    except Exception:
                        pass
            await asyncio.wait_for(page.close(), timeout=3)
    except Exception:
        pass


async def close_extra_pages(
    ctx: Any,
    keep: Any,
    keep_pages: Optional[set[Any]] = None,
    preserved_pages: Optional[list[Any]] = None,
) -> None:
    preserved = set(preserved_pages or [])
    if keep_pages:
        preserved.update(keep_pages)
    for p in list(getattr(ctx, "pages", [])):
        if p != keep and p not in preserved:
            try:
                await asyncio.wait_for(p.close(), timeout=3)
            except Exception:
                pass


async def try_direct_pdf(
    page: Any,
    ctx: Any,
    url: str,
    dest: Path,
    stage: str = "main_pdf",
    allow_navigation: bool = True,
    close_other_pages: bool = True,
    timeout: int = DL_TIMEOUT_MS,
    *,
    main_pdf_path: Optional[Path] = None,
    cfg: Optional[Config] = None,
    auto_mode: bool = False,
    event_bus: Any = None,
    ref: Optional[dict[str, Any]] = None,
    preserved_pages: Optional[list[Any]] = None,
) -> dict[str, Any]:
    """Attempt direct PDF fetch via ``ctx.request.get``, falling through to navigation on HTML/challenge."""
    preexisting_pages = set(getattr(ctx, "pages", []) or [])
    _emit(event_bus, stage, "direct_start", "start", url, f"allow_navigation={allow_navigation}", ref=ref)
    direct_fail_reason = "fetch_only_failed"

    request_timeout = direct_pdf_request_timeout_ms(url, stage, timeout, cfg=cfg)
    try:
        resp = await ctx.request.get(url, timeout=request_timeout, max_redirects=5)
        ct = response_content_type(resp.headers)
        cd = response_header(resp.headers, "content-disposition")
        _emit(event_bus, stage, "ctx.request.get", f"http_{resp.status}", url, ct[:80], ref=ref)
        prefetched_body: Optional[bytes] = None
        if resp.ok and stage == "si":
            asset_ext = content_disposition_asset_ext(cd) or content_type_to_asset_ext(ct)
            if not asset_ext and "octet-stream" in ct.lower():
                prefetched_body = await resp.body()
                if prefetched_body and prefetched_body.startswith(b"PK\x03\x04"):
                    asset_ext = ".zip"
                elif prefetched_body and prefetched_body.startswith(b"%PDF-"):
                    asset_ext = ".pdf"
            if asset_ext and asset_ext != ".pdf":
                body = prefetched_body if prefetched_body is not None else await resp.body()
                if body and not body_looks_like_html(body, cfg):
                    asset_dest = _replace_dest_ext(dest, asset_ext)
                    asset_dest.parent.mkdir(parents=True, exist_ok=True)
                    part = part_path_for(asset_dest)
                    part.write_bytes(body)
                    finalize_part_file(part, asset_dest)
                    kb = max(1, len(body) // 1024)
                    _emit(event_bus, stage, "ctx.request.get", STATUS_DOWNLOADED, url, f"{asset_ext} {kb} KB", ref=ref)
                    return {
                        "state": STATUS_DOWNLOADED,
                        "reason": "non_pdf_asset_saved",
                        "size_kb": kb,
                        "asset_ext": asset_ext,
                        "asset_path": str(asset_dest),
                        "path": str(asset_dest),
                    }
        if resp.ok and (
            "pdf" in ct.lower()
            or url.lower().endswith(".pdf")
            or "/pdf/" in url.lower()
            or "pdfft" in url.lower()
            or (stage == "si" and ("type=supplementary" in url.lower() or (prefetched_body is not None and prefetched_body.startswith(b"%PDF-")) or content_disposition_asset_ext(cd) == ".pdf"))
            or is_probable_pdf_source_url(url)
        ):
            body = prefetched_body if prefetched_body is not None else await resp.body()
            if body and len(body) > 5000:
                ok, reason = save_pdf_bytes_atomically(
                    body,
                    dest,
                    stage,
                    main_pdf_path=main_pdf_path,
                    institution_cfg=cfg,
                )
                if ok:
                    kb = len(body) // 1024
                    _emit(event_bus, stage, "ctx.request.get", STATUS_DOWNLOADED, url, f"{kb} KB", ref=ref)
                    return make_attempt(STATUS_DOWNLOADED, "ctx_request_fetch", kb, path=str(dest))
                direct_fail_reason = reason
                _emit(event_bus, stage, "ctx.request.get", STATUS_FAILED, url, reason, ref=ref)
                # P0 FIX: Do NOT return STATUS_FAILED when allow_navigation=True!
                # Fall through to page.goto() + barrier detection + CDP + viewer extraction.
            else:
                direct_fail_reason = "too_small"
                _emit(event_bus, stage, "ctx.request.get", STATUS_FAILED, url, "too_small", ref=ref)
    except Exception as exc:
        direct_fail_reason = "ctx_request_exception"
        _emit(event_bus, stage, "ctx.request.get", STATUS_FAILED, url, str(exc)[:120], ref=ref)
        # Fallback to bypassed streaming httpx on direct PDF/SI request timeout/pipe stall
        if stage == "si" or "beilstein" in url.lower() or is_probable_pdf_source_url(url):
            httpx_attempt = await download_asset_via_httpx(
                url,
                dest,
                ".pdf",
                timeout_ms=max(request_timeout, SI_PDF_REQUEST_TIMEOUT_MS),
                cfg=cfg,
                referer=getattr(page, "url", None),
                main_pdf_path=main_pdf_path,
                stage=stage,
                cookies=await _extract_cookies_for_url(ctx, url),
            )
            if httpx_attempt["state"] == STATUS_DOWNLOADED:
                _emit(event_bus, stage, "httpx_fallback", STATUS_DOWNLOADED, url, f"{httpx_attempt['size_kb']} KB", ref=ref)
                return httpx_attempt

    if not allow_navigation:
        return make_attempt(STATUS_FAILED, direct_fail_reason)

    pdf_body: Optional[bytes] = None
    dl_obj: Any = None
    cdp_capture: Optional[dict[str, Any]] = None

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

    # P0 FIX: Page-scoped listeners only (never ctx.on("response"))
    page.on("response", on_response)
    page.on("download", on_download)

    try:
        cdp_capture = await start_cdp_pdf_capture(ctx, page, stage, url, event_bus=event_bus, ref=ref)
        try:
            await page.goto(url, wait_until="load", timeout=timeout)
        except Exception as exc:
            if "ERR_ABORTED" in str(exc) and getattr(page, "url", "") and page.url != "about:blank":
                _emit(event_bus, stage, "page.goto", "aborted_continue", page.url, str(exc)[:120], ref=ref)
            else:
                _emit(event_bus, stage, "page.goto", STATUS_FAILED, url, str(exc)[:120], ref=ref)

        await page.wait_for_timeout(200)
        await handle_access_barrier(page, stage, auto_mode=auto_mode, cfg=cfg, event_bus=event_bus, ref=ref)

        wait_cycles = direct_capture_wait_cycles(getattr(page, "url", "") or url, stage)
        for _ in range(wait_cycles):
            if dl_obj or pdf_body:
                break
            await page.wait_for_timeout(200)

        cdp_wait_ms = 10_000 if "dl.acm.org" in lower_unquoted(getattr(page, "url", "") or url) else 1_500
        cdp_attempt = await save_from_cdp_pdf_capture(
            cdp_capture,
            dest,
            stage,
            wait_ms=cdp_wait_ms,
            main_pdf_path=main_pdf_path,
            institution_cfg=cfg,
            event_bus=event_bus,
            ref=ref,
        )
        if cdp_attempt["state"] == STATUS_DOWNLOADED:
            return cdp_attempt

        if dl_obj:
            dl_ext = _download_suggested_ext(dl_obj) if stage == "si" else ""
            if stage == "si" and dl_ext and dl_ext != ".pdf":
                saved = await save_asset_download(
                    dl_obj,
                    _replace_dest_ext(dest, dl_ext),
                    stage,
                    dl_ext,
                    institution_cfg=cfg,
                )
            else:
                saved = await save_download(
                    dl_obj,
                    dest,
                    stage,
                    main_pdf_path=main_pdf_path,
                    institution_cfg=cfg,
                )
            if saved["state"] == STATUS_DOWNLOADED:
                _emit(event_bus, stage, "download_event", STATUS_DOWNLOADED, page.url, f"{saved['size_kb']} KB", ref=ref)
                return saved
            _emit(event_bus, stage, "download_event", STATUS_FAILED, page.url, saved["reason"], ref=ref)

        if pdf_body and len(pdf_body) > 5000:
            ok, reason = save_pdf_bytes_atomically(
                pdf_body,
                dest,
                stage,
                main_pdf_path=main_pdf_path,
                institution_cfg=cfg,
            )
            if ok:
                kb = len(pdf_body) // 1024
                _emit(event_bus, stage, "response_body", STATUS_DOWNLOADED, page.url, f"{kb} KB", ref=ref)
                return make_attempt(STATUS_DOWNLOADED, "response_body", kb, path=str(dest))
            _emit(event_bus, stage, "response_body", STATUS_FAILED, page.url, reason, ref=ref)

        await maybe_wait_for_viewer_settle(page, stage, "post_direct_navigation", event_bus=event_bus, ref=ref)
        cdp_attempt = await save_from_cdp_pdf_capture(
            cdp_capture,
            dest,
            stage,
            wait_ms=3_000,
            main_pdf_path=main_pdf_path,
            institution_cfg=cfg,
            event_bus=event_bus,
            ref=ref,
        )
        if cdp_attempt["state"] == STATUS_DOWNLOADED:
            return cdp_attempt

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
        if viewer_attempt["state"] == STATUS_DOWNLOADED or (
            viewer_attempt["state"] == STATUS_MANUAL
            and viewer_attempt.get("reason") != "viewer_capture_failed"
        ):
            return viewer_attempt

        # Final streaming httpx fallback for large SI / Beilstein PDFs when viewer/CDP stalled
        if stage == "si" or "beilstein" in url.lower():
            httpx_attempt = await download_asset_via_httpx(
                url,
                dest,
                ".pdf",
                timeout_ms=max(request_timeout, SI_PDF_REQUEST_TIMEOUT_MS),
                cfg=cfg,
                referer=getattr(page, "url", None),
                main_pdf_path=main_pdf_path,
                stage=stage,
                cookies=await _extract_cookies_for_url(ctx, url),
            )
            if httpx_attempt["state"] == STATUS_DOWNLOADED:
                _emit(event_bus, stage, "httpx_fallback", STATUS_DOWNLOADED, url, f"{httpx_attempt['size_kb']} KB", ref=ref)
                return httpx_attempt

        _emit(event_bus, stage, "direct_complete", STATUS_FAILED, getattr(page, "url", url), "no_pdf_captured", ref=ref)
        return make_attempt(STATUS_FAILED, "no_pdf_captured")
    except ManualInterventionRequired as exc:
        return make_attempt(STATUS_MANUAL, exc.reason)
    finally:
        try:
            page.remove_listener("response", on_response)
            page.remove_listener("download", on_download)
        except Exception:
            pass
        await stop_cdp_pdf_capture(cdp_capture, stage, event_bus=event_bus, ref=ref)
        if close_other_pages:
            await close_extra_pages(
                ctx,
                page,
                keep_pages=preexisting_pages,
                preserved_pages=preserved_pages,
            )


async def _extract_cookies_for_url(ctx: Any, url: str) -> Optional[dict[str, str]]:
    if ctx is None:
        return None
    try:
        raw_cookies = await ctx.cookies(url)
        if not isinstance(raw_cookies, list):
            return None
        out: dict[str, str] = {}
        for item in raw_cookies:
            if isinstance(item, dict) and item.get("name") and item.get("value") is not None:
                out[str(item["name"])] = str(item["value"])
        return out or None
    except Exception:
        return None


def finalize_streamed_asset(
    part: Path,
    dest: Path,
    ext: str,
    *,
    stage: str = "si",
    main_pdf_path: Optional[Path] = None,
    institution_cfg: Optional[Config | InstitutionConfig] = None,
) -> dict[str, Any]:
    if not part.exists() or part.stat().st_size <= 0:
        cleanup_part_file(part)
        return make_attempt(STATUS_FAILED, "asset_stream_empty")
    try:
        with part.open("rb") as f:
            head = f.read(2048)
    except Exception:
        head = b""
    if body_looks_like_html(head, institution_cfg):
        cleanup_part_file(part)
        return make_attempt(STATUS_FAILED, "asset_stream_not_asset")
    if ext.lower() == ".pdf":
        ok, reason = looks_like_valid_pdf(
            part,
            stage,
            main_pdf_path=main_pdf_path,
            institution_cfg=institution_cfg,
        )
        if not ok:
            cleanup_part_file(part)
            return make_attempt(STATUS_FAILED, reason)
    finalize_part_file(part, dest)
    kb = max(1, dest.stat().st_size // 1024)
    return {
        "state": STATUS_DOWNLOADED,
        "reason": "non_pdf_asset_saved" if ext.lower() != ".pdf" else "downloaded",
        "size_kb": kb,
        "asset_ext": ext,
        "asset_path": str(dest),
        "path": str(dest),
    }


async def download_asset_via_httpx(
    url: str,
    dest: Path,
    ext: str,
    timeout_ms: int = ASSET_REQUEST_TIMEOUT_MS,
    *,
    cfg: Optional[Config] = None,
    referer: Optional[str] = None,
    main_pdf_path: Optional[Path] = None,
    stage: str = "si",
    cookies: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """Stream binary asset via bypassed ``httpx`` (``trust_env=False, proxy=None``) + atomic ``.part``."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = part_path_for(dest)
    eff_part = part
    cleanup_part_file(part)

    headers = {
        "User-Agent": BINARY_ASSET_USER_AGENT,
        "Accept": "*/*",
    }
    if referer and is_http_url(referer):
        headers["Referer"] = referer
    elif is_elsevier_ars_asset_url(url):
        headers["Referer"] = "https://www.sciencedirect.com/"

    timeout_s = max(5.0, timeout_ms / 1000.0)
    try:
        async with make_async_httpx_client(
            url,
            cfg,
            bypass=True,
            timeout=timeout_s,
            follow_redirects=True,
            cookies=cookies,
        ) as client:
            async with client.stream("GET", url, headers=headers) as resp:
                if resp.status_code >= 400:
                    return make_attempt(STATUS_FAILED, "asset_httpx_http_error", http_status=resp.status_code)
                inferred_ext = (
                    content_disposition_asset_ext(resp.headers.get("content-disposition", ""))
                    or content_type_to_asset_ext(resp.headers.get("content-type", ""))
                )
                eff_ext = inferred_ext if (inferred_ext and (ext == ".bin" or (stage == "si" and not url.lower().endswith(".pdf")))) else ext
                eff_dest = _replace_dest_ext(dest, eff_ext, ext) if eff_ext != ext else dest
                eff_part = part_path_for(eff_dest)
                cleanup_part_file(eff_part)
                with open(eff_part, "wb") as f:
                    async for chunk in resp.aiter_bytes(chunk_size=131072):
                        if chunk:
                            f.write(chunk)
                    f.flush()
                    os.fsync(f.fileno())
                return finalize_streamed_asset(
                    eff_part,
                    eff_dest,
                    eff_ext,
                    stage=stage,
                    main_pdf_path=main_pdf_path,
                    institution_cfg=cfg,
                )
    except Exception as exc:
        cleanup_part_file(eff_part)
        if eff_part != part:
            cleanup_part_file(part)
        return make_attempt(STATUS_FAILED, "asset_httpx_fetch_failed", error=str(exc)[:160])


def download_asset_via_urllib(
    url: str,
    dest: Path,
    ext: str,
    timeout_ms: int = ASSET_REQUEST_TIMEOUT_MS,
    *,
    cfg: Optional[Config] = None,
    referer: Optional[str] = None,
    main_pdf_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Stream binary asset via Clash-bypassed ``urllib`` opener + atomic ``.part``."""
    total_timeout_s = max(1.0, timeout_ms / 1000.0)
    socket_timeout_s = max(1.0, min(total_timeout_s, ASSET_SOCKET_TIMEOUT_MS / 1000.0))
    stall_timeout_s = max(socket_timeout_s, ASSET_STALL_TIMEOUT_MS / 1000.0)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = part_path_for(dest)
    cleanup_part_file(part)

    headers = {
        "User-Agent": BINARY_ASSET_USER_AGENT,
        "Accept": "*/*",
    }
    if referer and is_http_url(referer):
        headers["Referer"] = referer
    elif is_elsevier_ars_asset_url(url):
        headers["Referer"] = "https://www.sciencedirect.com/"

    opener = make_urllib_opener(url, cfg, bypass=True)
    try:
        req = Request(url, headers=headers)
        deadline = time.monotonic() + total_timeout_s
        with opener.open(req, timeout=socket_timeout_s) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            content_type = resp.headers.get("content-type", "")
            content_disp = resp.headers.get("content-disposition", "")
            inferred_ext = content_disposition_asset_ext(content_disp) or content_type_to_asset_ext(content_type)
            if inferred_ext and (ext == ".bin" or ext not in KNOWN_ASSET_EXTENSIONS):
                dest = _replace_dest_ext(dest, inferred_ext, ext)
                ext = inferred_ext
                part = part_path_for(dest)
                cleanup_part_file(part)
            first = resp.read(2048)
            if not first or body_looks_like_html(first, cfg):
                return make_attempt(
                    STATUS_FAILED,
                    "asset_urllib_not_asset",
                    http_status=status,
                    content_type=content_type,
                )
            with part.open("wb") as f:
                f.write(first)
                last_progress = time.monotonic()
                while True:
                    now = time.monotonic()
                    if now >= deadline:
                        return make_attempt(STATUS_FAILED, "asset_urllib_total_timeout")
                    if now - last_progress >= stall_timeout_s:
                        return make_attempt(STATUS_FAILED, "asset_urllib_stall_timeout")
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    last_progress = time.monotonic()
        return finalize_streamed_asset(
            part,
            dest,
            ext,
            main_pdf_path=main_pdf_path,
            institution_cfg=cfg,
        )
    except HTTPError as exc:
        return make_attempt(STATUS_FAILED, "asset_urllib_http_error", http_status=exc.code)
    except TimeoutError:
        return make_attempt(STATUS_FAILED, "asset_urllib_socket_timeout")
    except (URLError, OSError) as exc:
        return make_attempt(STATUS_FAILED, "asset_urllib_fetch_failed", error=str(exc)[:160])
    finally:
        cleanup_part_file(part)


async def try_current_page_asset_click(
    page: Any,
    url: str,
    dest: Path,
    stage: str,
    ext: str,
    timeout: int = DL_TIMEOUT_MS,
    *,
    cfg: Optional[Config] = None,
    event_bus: Any = None,
    ref: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    dl_obj = None

    def on_download(dl: Any) -> None:
        nonlocal dl_obj
        if dl_obj is None:
            dl_obj = dl

    page.on("download", on_download)
    try:
        clicked = await page.evaluate(
            """(url) => {
                const anchors = Array.from(document.querySelectorAll('a[href]'));
                const target = anchors.find((a) => (a.href || '') === url);
                if (!target) return false;
                target.scrollIntoView({block: 'center', inline: 'nearest'});
                target.click();
                return true;
            }""",
            url,
        )
        _emit(event_bus, stage, "asset_current_page_click", "clicked" if clicked else "no_match", url, "", ref=ref)
        if not clicked:
            return None

        for _ in range(max(20, timeout // 200)):
            if dl_obj:
                break
            await page.wait_for_timeout(200)

        if not dl_obj:
            return None

        saved = await save_asset_download(dl_obj, dest, stage, ext, institution_cfg=cfg)
        if saved["state"] == STATUS_DOWNLOADED:
            _emit(event_bus, stage, "asset_current_page_click", STATUS_DOWNLOADED, url, f"{ext} {saved['size_kb']} KB", ref=ref)
            return saved
        return None
    except Exception as exc:
        _emit(event_bus, stage, "asset_current_page_click", STATUS_FAILED, url, str(exc)[:120], ref=ref)
        return None
    finally:
        try:
            page.remove_listener("download", on_download)
        except Exception:
            pass


async def try_direct_asset(
    page: Any,
    ctx: Any,
    url: str,
    dest_base: Path,
    stage: str = "si",
    timeout: int = DL_TIMEOUT_MS,
    *,
    cfg: Optional[Config] = None,
    auto_mode: bool = False,
    main_pdf_path: Optional[Path] = None,
    event_bus: Any = None,
    ref: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Download non-PDF SI binary asset using click -> bypassed httpx -> urllib -> ctx.request -> goto."""
    ext = url_asset_extension(url) or ".bin"
    dest = dest_base.with_name(f"{dest_base.name}{ext}")
    _emit(event_bus, stage, "asset_start", "start", url, ext, ref=ref)

    if not is_elsevier_ars_asset_url(url):
        clicked_attempt = await try_current_page_asset_click(
            page,
            url,
            dest,
            stage,
            ext,
            timeout=timeout,
            cfg=cfg,
            event_bus=event_bus,
            ref=ref,
        )
        if clicked_attempt and clicked_attempt["state"] == STATUS_DOWNLOADED:
            return clicked_attempt

    if is_elsevier_ars_asset_url(url):
        httpx_timeout = max(timeout, ASSET_REQUEST_TIMEOUT_MS)
        httpx_attempt = await download_asset_via_httpx(
            url,
            dest,
            ext,
            httpx_timeout,
            cfg=cfg,
            referer=getattr(page, "url", None),
            main_pdf_path=main_pdf_path,
        )
        if httpx_attempt["state"] == STATUS_DOWNLOADED:
            _emit(event_bus, stage, "asset_httpx_get", STATUS_DOWNLOADED, url, f"{ext} {httpx_attempt['size_kb']} KB", ref=ref)
            return httpx_attempt
        urllib_attempt = await asyncio.to_thread(
            download_asset_via_urllib,
            url,
            dest,
            ext,
            httpx_timeout,
            cfg=cfg,
            referer=getattr(page, "url", None),
            main_pdf_path=main_pdf_path,
        )
        if urllib_attempt["state"] == STATUS_DOWNLOADED:
            _emit(event_bus, stage, "asset_urllib_get", STATUS_DOWNLOADED, url, f"{ext} {urllib_attempt['size_kb']} KB", ref=ref)
            return urllib_attempt

    try:
        request_timeout = asset_request_timeout_ms(url, timeout)
        req_headers = {"Referer": page.url} if is_http_url(getattr(page, "url", "")) else None
        resp = await ctx.request.get(url, timeout=request_timeout, max_redirects=5, headers=req_headers)
        ct = response_content_type(resp.headers)
        cd = response_header(resp.headers, "content-disposition")
        _emit(event_bus, stage, "asset_request.get", f"http_{resp.status}", url, ct[:80], ref=ref)
        if resp.ok:
            inferred_ext = content_disposition_asset_ext(cd) or content_type_to_asset_ext(ct)
            if inferred_ext and (ext == ".bin" or ext not in KNOWN_ASSET_EXTENSIONS):
                ext = inferred_ext
                dest = dest_base.with_name(f"{dest_base.name}{ext}")
            body = await resp.body()
            if body and not body_looks_like_html(body, cfg):
                dest.parent.mkdir(parents=True, exist_ok=True)
                part = part_path_for(dest)
                part.write_bytes(body)
                saved = finalize_streamed_asset(
                    part,
                    dest,
                    ext,
                    main_pdf_path=main_pdf_path,
                    institution_cfg=cfg,
                )
                if saved["state"] == STATUS_DOWNLOADED:
                    _emit(event_bus, stage, "asset_request.get", STATUS_DOWNLOADED, url, f"{ext} {saved['size_kb']} KB", ref=ref)
                    return saved
    except Exception as exc:
        _emit(event_bus, stage, "asset_request.get", STATUS_FAILED, url, str(exc)[:120], ref=ref)

    if is_elsevier_ars_asset_url(url):
        return make_attempt(STATUS_FAILED, "asset_fetch_failed")

    dl_obj = None

    def on_download(dl: Any) -> None:
        nonlocal dl_obj
        if dl_obj is None:
            dl_obj = dl

    page.on("download", on_download)
    try:
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
        except Exception as exc:
            _emit(event_bus, stage, "asset_page.goto", STATUS_FAILED, url, str(exc)[:120], ref=ref)
        for _ in range(20):
            if dl_obj:
                break
            await page.wait_for_timeout(200)
        if dl_obj:
            saved = await save_asset_download(dl_obj, dest, stage, ext, institution_cfg=cfg)
            if saved["state"] == STATUS_DOWNLOADED:
                _emit(event_bus, stage, "asset_download_event", STATUS_DOWNLOADED, url, f"{ext} {saved['size_kb']} KB", ref=ref)
                return saved
        await page.wait_for_timeout(200)
        await handle_access_barrier(page, stage, auto_mode=auto_mode, cfg=cfg, event_bus=event_bus, ref=ref)
    except ManualInterventionRequired as exc:
        return make_attempt(STATUS_MANUAL, exc.reason)
    finally:
        try:
            page.remove_listener("download", on_download)
        except Exception:
            pass

    return make_attempt(STATUS_FAILED, "asset_fetch_failed")


async def try_browser_pdf_navigation_candidate(
    ctx: Any,
    url: str,
    dest: Path,
    stage: str,
    *,
    main_pdf_path: Optional[Path] = None,
    cfg: Optional[Config] = None,
    auto_mode: bool = False,
    event_bus: Any = None,
    ref: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    nav_page = await ctx.new_page()
    keep_page = False
    try:
        _emit(event_bus, stage, "viewer_browser_nav", "start", url, "", ref=ref)
        attempt = await try_direct_pdf(
            nav_page,
            ctx,
            url,
            dest,
            stage=stage,
            allow_navigation=True,
            close_other_pages=False,
            main_pdf_path=main_pdf_path,
            cfg=cfg,
            auto_mode=auto_mode,
            event_bus=event_bus,
            ref=ref,
        )
        if attempt["state"] == STATUS_MANUAL:
            keep_page = True
            attempt["auto_retry_page"] = nav_page
        return attempt
    finally:
        if not keep_page:
            await close_page_quietly(nav_page)


__all__ = [
    "ASSET_REQUEST_TIMEOUT_MS",
    "BINARY_ASSET_USER_AGENT",
    "DL_TIMEOUT_MS",
    "JS_FETCH_PAGE_PDF",
    "NAV_TIMEOUT_MS",
    "RESPONSE_BODY_TIMEOUT_MS",
    "asset_request_timeout_ms",
    "body_looks_like_html",
    "can_continue_after_navigation_error",
    "cdp_response_is_pdf_candidate",
    "close_extra_pages",
    "close_page_quietly",
    "direct_capture_wait_cycles",
    "direct_pdf_request_timeout_ms",
    "download_asset_via_httpx",
    "download_asset_via_urllib",
    "fetch_pdf_from_viewer",
    "fetch_pdf_via_page_context",
    "file_sha256",
    "finalize_streamed_asset",
    "inspect_pdf_surface",
    "is_elsevier_ars_asset_url",
    "is_retryable_navigation_error",
    "is_session_closed_error",
    "looks_like_valid_pdf",
    "make_attempt",
    "maybe_wait_for_viewer_settle",
    "pdf_js_fetch_timeout_ms",
    "response_body_with_timeout",
    "response_content_type",
    "save_asset_download",
    "save_download",
    "save_from_cdp_pdf_capture",
    "save_pdf_bytes_atomically",
    "start_cdp_pdf_capture",
    "stop_cdp_pdf_capture",
    "try_browser_pdf_navigation_candidate",
    "try_current_page_asset_click",
    "try_direct_asset",
    "try_direct_pdf",
]
