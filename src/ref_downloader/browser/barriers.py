"""Full-DOM access barrier, captcha, and config-driven institutional paywall detectors."""

from __future__ import annotations

import os
import time
from typing import Any, Optional
from urllib.parse import urlparse

from ref_downloader.config import Config, InstitutionConfig
from ref_downloader.publishers.urls import lower_unquoted

# P0 FIX: Inspect up to 120,000 chars of outerHTML and 16,000 chars of bodyText
# (previous 6,000-char outerHTML truncation hid ACS /article-pdf/ links and IOP/Wiley markers).
HTML_SNAPSHOT_MAX_CHARS = 120_000
BODY_TEXT_SNAPSHOT_MAX_CHARS = 16_000

CAPTCHA_WAIT_MS = int(os.environ.get("REF_DOWNLOADER_CAPTCHA_WAIT_MS", "10000"))
AUTO_CAPTCHA_WAIT_MS = int(os.environ.get("REF_DOWNLOADER_AUTO_CAPTCHA_WAIT_MS", "15000"))

CAPTCHA_SELECTORS = (
    "#px-captcha, "
    "#mpanel1, "
    ".verify-img-panel, "
    "div.cf-turnstile, "
    "#cf-challenge-running, "
    ".cf-browser-verification, "
    "#challenge-form, "
    "iframe[src*='hcaptcha'], "
    "iframe[src*='recaptcha']"
)

CHALLENGE_URL_PATTERNS: tuple[str, ...] = (
    "captcha",
    "__cf_chl",
    "cf_chl",
    "/cdn-cgi/challenge-platform",
    "px-captcha",
)

CAPTCHA_TITLE_PATTERNS: tuple[str, ...] = (
    "just a moment",
    "attention required",
    "security check",
    "one more step",
    "please verify",
    "access denied",
)

# Legitimate Cloudflare / AIP-loading title markers
CLOUDFLARE_TITLE_PATTERNS: tuple[str, ...] = (
    "just a moment",
    "attention required",
    "security check",
    "please verify",
    "access denied",
    "请稍候",
    "请稍后",
)

# Strong Cloudflare challenge markers (safe against cdnjs/cloudflareinsights/<noscript> in normal pages)
CLOUDFLARE_TEXT_PATTERNS: tuple[str, ...] = (
    "cf-mitigated",
    "verify you are human",
    "checking your browser",
    "checking if the site connection is secure",
    "sorry, you have been blocked",
    "please enable cookies",
    "enable javascript and cookies to continue",
    "ray id",
    "/cdn-cgi/challenge-platform",
)

CLOUDFLARE_HTML_STRONG_PATTERNS: tuple[str, ...] = (
    "cf-mitigated",
    "/cdn-cgi/challenge-platform",
    "cf-browser-verification",
    "cf-challenge-running",
)

RADWARE_TITLE_PATTERNS: tuple[str, ...] = (
    "radware bot manager captcha",
)

RADWARE_TEXT_PATTERNS: tuple[str, ...] = (
    "radware",
    "we apologize for the inconvenience",
    "confirm you are a human",
)

ELSEVIER_ERROR_TEXT_PATTERNS: tuple[str, ...] = (
    "there was a problem providing the content you requested",
    "please contact our support team for more information",
)

REQUEST_REJECTED_TITLE_PATTERNS: tuple[str, ...] = (
    "request rejected",
)

REQUEST_REJECTED_TEXT_PATTERNS: tuple[str, ...] = (
    "the requested url was rejected",
    "support id",
)

ELSEVIER_PDF_SECURITY_TITLE_PATTERNS: tuple[str, ...] = (
    "security verification",
)

ELSEVIER_PDF_SECURITY_TEXT_PATTERNS: tuple[str, ...] = (
    "request verification: in progress",
    "if you are unable to access your content",
    "please supply the following details",
    "request id:",
    "utc time:",
)


class ManualInterventionRequired(Exception):
    """Raised when a page requires user login, challenge solving, or manual takeover."""

    def __init__(self, reason: str, url: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.url = url


def contains_any_token(text: str, patterns: tuple[str, ...] | list[str]) -> bool:
    lowered = (text or "").lower()
    return any((pat or "").lower() in lowered for pat in patterns if pat)


def is_elsevier_crasolve_shell(url: str) -> bool:
    lowered = (url or "").lower()
    return "sciencedirect.com" in lowered and "crasolve=1" in lowered and "/pdfft" in lowered


def _extract_institution_cfg(cfg: Optional[Config | InstitutionConfig]) -> InstitutionConfig:
    if cfg is None:
        return InstitutionConfig()
    if isinstance(cfg, InstitutionConfig):
        return cfg
    inst = getattr(cfg, "institution", None)
    return inst if isinstance(inst, InstitutionConfig) else InstitutionConfig()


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


async def page_marker_snapshot(page: Any) -> dict[str, str]:
    """Capture title, up to 16,000 chars of bodyText, and up to 120,000 chars of outerHTML."""
    try:
        data = await page.evaluate(
            f"""() => {{
                const html = (document.documentElement && document.documentElement.outerHTML) || '';
                const bodyText = (document.body && document.body.innerText) || '';
                return {{
                    title: document.title || '',
                    bodyText: bodyText.slice(0, {BODY_TEXT_SNAPSHOT_MAX_CHARS}),
                    html: html.slice(0, {HTML_SNAPSHOT_MAX_CHARS}),
                }};
            }}"""
        )
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    return {
        "title": (data.get("title") or "").strip(),
        "body_text": (data.get("bodyText") or "").strip(),
        "html": (data.get("html") or "").strip(),
    }


def detect_institutional_auth_redirect(
    url: str,
    title: str = "",
    body_text: str = "",
    cfg: Optional[Config | InstitutionConfig] = None,
) -> Optional[dict[str, str]]:
    """Detect institutional SSO redirect strictly from configured ``[institution]`` rules."""
    inst = _extract_institution_cfg(cfg)
    url_l = lower_unquoted(url or "")
    host = (urlparse(url_l).hostname or "").lower()
    title_l = (title or "").lower()
    body_l = (body_text or "").lower()

    for auth_host in inst.auth_hosts:
        ah = (auth_host or "").strip().lower().lstrip(".")
        if ah and (host == ah or host.endswith(f".{ah}")):
            return {"kind": "auth_redirect", "reason": "institution_auth_redirect", "url": url}

    for frag in inst.auth_url_fragments:
        fl = (frag or "").strip().lower()
        if fl and fl in url_l:
            return {"kind": "auth_redirect", "reason": "institution_auth_redirect", "url": url}

    for pat in inst.auth_page_titles:
        pl = (pat or "").strip().lower()
        if pl and pl in title_l:
            return {"kind": "auth_redirect", "reason": "institution_auth_redirect", "url": url}

    return None


def detect_institutional_paywall(
    url: str,
    title: str = "",
    body_text: str = "",
    html: str = "",
    stage: str = "",
    cfg: Optional[Config | InstitutionConfig] = None,
) -> Optional[dict[str, str]]:
    """Detect publisher paywall / institutional login turn-away pages for ``main_pdf`` only."""
    sso = detect_institutional_auth_redirect(url, title=title, body_text=body_text, cfg=cfg)
    if sso:
        return sso

    if stage != "main_pdf":
        return None

    url_l = lower_unquoted(url or "")
    body_l = (body_text or "").lower()
    html_l = (html or "").lower()

    # ECS / IOPscience abstract-only turn-away panel
    if "iopscience.iop.org" in url_l and "/pdf" not in urlparse(url_l).path:
        if (
            "wd-jnl-art-turn-away-panel" in html_l
            or "saloginbutton" in html_l
            or "not registered by an institution" in body_l
            or "access through your institution" in body_l
            or "purchase access" in body_l
        ):
            return {"kind": "auth_redirect", "reason": "institutional_login_required", "url": url}

    # Wiley Online Library (incl. chemistry-europe) bounced to /doi/abs/ paywall
    if "onlinelibrary.wiley.com" in url_l and "/doi/abs/" in url_l:
        if (
            "get access" in body_l
            or "institutional login" in body_l
            or "purchase instant access" in body_l
            or "log in to wiley" in body_l
            or "access-denial" in html_l
            or "get-access" in html_l
            or "institutional-login" in html_l
        ):
            return {"kind": "auth_redirect", "reason": "institutional_login_required", "url": url}

    # ACS 2026 Silverchair abstract-only page without unlocked /article-pdf/ link
    if "pubs.acs.org" in url_l and "/article-abstract/" in url_l and "/article-pdf/" not in html_l:
        if (
            "redirectedfrom=pdf" in url_l
            or "get access" in body_l
            or "access options" in body_l
            or "institutional access" in body_l
            or "log in via" in body_l
            or "purchase" in body_l
            or "access-options" in html_l
            or "get-access" in html_l
            or "paywall" in html_l
        ):
            return {"kind": "auth_redirect", "reason": "institutional_login_required", "url": url}

    # Taylor & Francis / Science / Atypon turn-away paywall markers
    if ("tandfonline.com" in url_l or "science.org" in url_l) and "/doi/pdf" not in url_l:
        if (
            "get access" in body_l
            or "purchase access" in body_l
            or "institutional login" in body_l
            or "access-denial" in html_l
        ):
            return {"kind": "auth_redirect", "reason": "institutional_login_required", "url": url}

    return None


async def inspect_access_barrier(
    page: Any,
    stage: str = "",
    cfg: Optional[Config | InstitutionConfig] = None,
) -> Optional[dict[str, str]]:
    """Inspect a live Playwright page for SSO redirects, bot challenges, and paywalls."""
    raw_url = getattr(page, "url", "") or ""
    url = raw_url.lower()

    title = ""
    try:
        title = (await page.title()).strip()
    except Exception:
        title = ""

    auth_hit = detect_institutional_auth_redirect(raw_url, title=title, cfg=cfg)
    if auth_hit:
        return auth_hit

    if is_elsevier_crasolve_shell(raw_url):
        return {"kind": "publisher_shell", "reason": "elsevier_crasolve_shell", "url": raw_url}

    snapshot = await page_marker_snapshot(page)
    if not title:
        title = snapshot["title"]
    body_text = snapshot["body_text"].lower()
    html = snapshot["html"].lower()
    title_lower = title.lower()

    auth_hit = detect_institutional_auth_redirect(raw_url, title=title, body_text=body_text, cfg=cfg)
    if auth_hit:
        return auth_hit

    if contains_any_token(title_lower, RADWARE_TITLE_PATTERNS) or (
        contains_any_token(body_text, RADWARE_TEXT_PATTERNS) and "captcha" in body_text
    ):
        return {"kind": "publisher_shell", "reason": "radware_bot_manager", "url": raw_url}

    if "pdf.sciencedirectassets.com" in url and (
        contains_any_token(title_lower, ELSEVIER_PDF_SECURITY_TITLE_PATTERNS)
        or contains_any_token(body_text, ELSEVIER_PDF_SECURITY_TEXT_PATTERNS)
    ):
        return {
            "kind": "publisher_shell",
            "reason": "elsevier_pdf_security_verification",
            "url": raw_url,
        }

    if "sciencedirect.com" in url and all(pat in body_text for pat in ELSEVIER_ERROR_TEXT_PATTERNS):
        return {"kind": "publisher_shell", "reason": "elsevier_content_error", "url": raw_url}

    if contains_any_token(title_lower, REQUEST_REJECTED_TITLE_PATTERNS) and contains_any_token(
        body_text, REQUEST_REJECTED_TEXT_PATTERNS
    ):
        return {"kind": "publisher_shell", "reason": "request_rejected_page", "url": raw_url}

    try:
        locator = page.locator(CAPTCHA_SELECTORS)
        if await locator.count() > 0:
            for loc in await locator.all():
                if await loc.is_visible():
                    return {"kind": "captcha", "reason": "captcha_dom_detected", "url": raw_url}
    except Exception:
        pass

    if contains_any_token(body_text, CLOUDFLARE_TEXT_PATTERNS) or contains_any_token(
        html, CLOUDFLARE_HTML_STRONG_PATTERNS
    ):
        if contains_any_token(title_lower, CLOUDFLARE_TITLE_PATTERNS) or any(
            pat in url for pat in CHALLENGE_URL_PATTERNS
        ):
            return {"kind": "captcha", "reason": "cloudflare_challenge_page", "url": raw_url}

    if title and len(title) < 60:
        if any(pat in title_lower for pat in CAPTCHA_TITLE_PATTERNS) and any(
            pat in url for pat in CHALLENGE_URL_PATTERNS
        ):
            return {"kind": "captcha", "reason": "challenge_title_detected", "url": raw_url}

    # Explicit human/slider CAPTCHA pages (e.g. Magtech /EN/human-captcha with ajcaptcha)
    url_path = (urlparse(raw_url).path or "").lower()
    if (
        "/human-captcha" in url_path
        or "ajcaptcha" in html
        or (
            any(pat in url for pat in CHALLENGE_URL_PATTERNS)
            and (
                "please verify" in body_text
                or "请完成验证" in body_text
                or "滑动验证" in body_text
                or "/captcha" in url_path
            )
        )
    ):
        return {"kind": "captcha", "reason": "captcha_dom_detected", "url": raw_url}

    paywall = detect_institutional_paywall(
        raw_url,
        title=title,
        body_text=body_text,
        html=html,
        stage=stage,
        cfg=cfg,
    )
    if paywall:
        return paywall

    return None


async def handle_access_barrier(
    page: Any,
    stage: str,
    timeout: Optional[int] = None,
    *,
    auto_mode: bool = False,
    cfg: Optional[Config | InstitutionConfig] = None,
    event_bus: Any = None,
    ref: Optional[dict[str, Any]] = None,
) -> bool:
    """Wait briefly for auto-clearing challenges or raise ``ManualInterventionRequired``."""
    eff_timeout = timeout if timeout is not None else (AUTO_CAPTCHA_WAIT_MS if auto_mode else CAPTCHA_WAIT_MS)
    barrier = await inspect_access_barrier(page, stage=stage, cfg=cfg)
    if not barrier:
        return False

    if barrier["kind"] in ("auth_redirect", "publisher_shell"):
        _emit(event_bus, stage, "inspect_access_barrier", "manual_pending", barrier["url"], barrier["reason"], ref=ref)
        raise ManualInterventionRequired(barrier["reason"], barrier["url"])

    _emit(event_bus, stage, "inspect_access_barrier", "challenge_wait", barrier["url"], barrier["reason"], ref=ref)
    deadline = time.monotonic() + (max(0, eff_timeout) / 1000.0)
    barrier_after: Optional[dict[str, str]] = barrier
    try:
        while True:
            rem_ms = int((deadline - time.monotonic()) * 1000)
            if rem_ms <= 0:
                break
            await page.wait_for_timeout(min(400, rem_ms))
            barrier_after = await inspect_access_barrier(page, stage=stage, cfg=cfg)
            if not barrier_after:
                _emit(event_bus, stage, "challenge_wait", "resolved", getattr(page, "url", ""), "", ref=ref)
                return True
            if barrier_after["kind"] in ("auth_redirect", "publisher_shell"):
                break
    except Exception:
        pass

    final_barrier = await inspect_access_barrier(page, stage=stage, cfg=cfg)
    if not final_barrier:
        _emit(event_bus, stage, "challenge_wait", "resolved", getattr(page, "url", ""), "", ref=ref)
        return True

    # Preserve the actual barrier reason (e.g. cloudflare_challenge_page / radware_bot_manager)
    # so Edge -> CloakBrowser auto-routing and circuit breakers see the true cause.
    reason = final_barrier.get("reason") or barrier.get("reason") or "captcha_timeout"
    _emit(event_bus, stage, "post_wait_barrier", "manual_pending", final_barrier["url"], reason, ref=ref)
    raise ManualInterventionRequired(reason, final_barrier["url"])


__all__ = [
    "AUTO_CAPTCHA_WAIT_MS",
    "BODY_TEXT_SNAPSHOT_MAX_CHARS",
    "CAPTCHA_SELECTORS",
    "CAPTCHA_TITLE_PATTERNS",
    "CAPTCHA_WAIT_MS",
    "CHALLENGE_URL_PATTERNS",
    "CLOUDFLARE_TEXT_PATTERNS",
    "CLOUDFLARE_TITLE_PATTERNS",
    "ELSEVIER_ERROR_TEXT_PATTERNS",
    "ELSEVIER_PDF_SECURITY_TEXT_PATTERNS",
    "ELSEVIER_PDF_SECURITY_TITLE_PATTERNS",
    "HTML_SNAPSHOT_MAX_CHARS",
    "ManualInterventionRequired",
    "RADWARE_TEXT_PATTERNS",
    "RADWARE_TITLE_PATTERNS",
    "REQUEST_REJECTED_TEXT_PATTERNS",
    "REQUEST_REJECTED_TITLE_PATTERNS",
    "contains_any_token",
    "detect_institutional_auth_redirect",
    "detect_institutional_paywall",
    "handle_access_barrier",
    "inspect_access_barrier",
    "is_elsevier_crasolve_shell",
    "page_marker_snapshot",
]
