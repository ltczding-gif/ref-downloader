"""Direct vs proxy transport router and Clash/Mihomo bypass helpers."""

from __future__ import annotations

import importlib.util
import ipaddress
import os
import urllib.request
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

from ref_downloader.config import Config, DEFAULT_PUBLISHER_BYPASS_DOMAINS

NON_BYPASSED_API_DOMAINS: tuple[str, ...] = (
    "api.crossref.org",
    "api.openalex.org",
    "api.unpaywall.org",
    "api.semanticscholar.org",
    "api.datacite.org",
    "opencitations.net",
    "eutils.ncbi.nlm.nih.gov",
    "europepmc.org",
    "arxiv.org",
    "zenodo.org",
)


def extract_host(url_or_host: str) -> str:
    """Extract normalized lowercase hostname (without port or brackets) from URL or host."""
    raw = (url_or_host or "").strip()
    if not raw:
        return ""
    if "://" not in raw and not raw.startswith("[") and raw.count(":") >= 2 and "/" not in raw:
        try:
            return ipaddress.ip_address(raw).compressed.lower()
        except ValueError:
            pass
    candidate = raw if "://" in raw else f"https://{raw}"
    try:
        parsed = urlparse(candidate)
        host = (parsed.hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return ""
    return host


def _normalize_domain_entry(entry: str) -> str:
    text = (entry or "").strip().lower()
    if not text:
        return ""
    if "://" in text or text.startswith("["):
        return extract_host(text)
    if text.startswith("*."):
        text = text[2:]
    elif text.startswith("."):
        text = text[1:]
    if "/" in text:
        text = text.split("/", 1)[0]
    if text.count(":") >= 2:
        try:
            return ipaddress.ip_address(text).compressed.lower()
        except ValueError:
            pass
    if ":" in text:
        text = text.split(":", 1)[0]
    return text.strip(".")


def get_bypass_domains(cfg: Optional[Config] = None) -> list[str]:
    """Return deduplicated academic publisher + institution auth domains to bypass."""
    if cfg is None:
        raw_list: list[str] = list(DEFAULT_PUBLISHER_BYPASS_DOMAINS)
    else:
        base = cfg.network.publisher_bypass_domains or list(DEFAULT_PUBLISHER_BYPASS_DOMAINS)
        raw_list = [
            *base,
            *(cfg.network.extra_bypass_domains or []),
            *(cfg.institution.auth_hosts or []),
        ]

    seen: set[str] = set()
    out: list[str] = []
    for item in raw_list:
        dom = _normalize_domain_entry(item)
        if dom and dom not in seen:
            seen.add(dom)
            out.append(dom)
    return out


def _is_loopback_host(host: str) -> bool:
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def should_bypass_proxy(url_or_host: str, cfg: Optional[Config] = None) -> bool:
    """Return True if *url_or_host* should bypass Clash/system proxy and connect direct."""
    host = extract_host(url_or_host)
    if not host:
        return False
    if _is_loopback_host(host):
        return True
    if cfg is not None and not cfg.network.bypass_clash_for_publishers:
        return False

    for domain in get_bypass_domains(cfg):
        if host == domain or host.endswith(f".{domain}"):
            return True
    return False


def build_no_proxy_env(
    cfg: Optional[Config] = None,
    existing: Optional[str] = None,
) -> str:
    """Build a comma-separated NO_PROXY string for subprocesses and standard clients."""
    tokens: list[str] = ["localhost", "127.0.0.1", "::1"]
    base_existing = existing if existing is not None else os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    if base_existing:
        for part in base_existing.split(","):
            p = part.strip()
            if p:
                tokens.append(p)

    if cfg is None or cfg.network.bypass_clash_for_publishers:
        tokens.extend(get_bypass_domains(cfg))

    seen: set[str] = set()
    out: list[str] = []
    for tok in tokens:
        key = tok.lower()
        if key not in seen:
            seen.add(key)
            out.append(tok)
    return ",".join(out)


def build_chromium_proxy_bypass_list(cfg: Optional[Config] = None) -> str:
    """Build Chromium ``--proxy-bypass-list`` emitting both ``domain`` and ``*.domain``."""
    if cfg is not None and not cfg.network.bypass_clash_for_publishers:
        return ""

    entries: list[str] = []
    seen: set[str] = set()
    for domain in get_bypass_domains(cfg):
        for form in (domain, f"*.{domain}"):
            if form not in seen:
                seen.add(form)
                entries.append(form)
    return ";".join(entries)


def _has_socksio() -> bool:
    return importlib.util.find_spec("socksio") is not None


def _is_socks_proxy(proxy_url: str) -> bool:
    lowered = (proxy_url or "").strip().lower()
    return lowered.startswith(("socks5://", "socks5h://", "socks4://", "socks4a://", "socks://"))


def _normalize_proxy_url(raw: str) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    if "://" in val:
        return val
    # Handle Windows WinINET multi-scheme form `http=127.0.0.1:7897;https=127.0.0.1:7897`
    if "=" in val and ";" in val:
        mapping = {}
        for part in val.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                mapping[k.strip().lower()] = v.strip()
        picked = mapping.get("https") or mapping.get("http") or next(iter(mapping.values()), "")
        val = picked
    if val and "://" not in val:
        val = f"http://{val}"
    return val


def _first_http_proxy_from_env() -> Optional[str]:
    for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        val = _normalize_proxy_url(os.environ.get(var) or "")
        if val and not _is_socks_proxy(val):
            return val
    try:
        sys_proxies = urllib.request.getproxies()
    except Exception:
        sys_proxies = {}
    for key in ("https", "http"):
        val = _normalize_proxy_url(sys_proxies.get(key) or "")
        if val and not _is_socks_proxy(val):
            return val
    return None


def resolve_api_proxy(cfg: Optional[Config] = None) -> tuple[Optional[str], Optional[str]]:
    """Resolve effective proxy URL for non-bypassed metadata/OA APIs.

    Returns ``(proxy_url, warning_message)``. Guards against ``socks5://`` crashes
    when ``socksio`` is not installed.
    """
    policy = (cfg.network.api_proxy if cfg is not None else "auto").strip()
    lowered = policy.lower()
    if not policy or lowered == "direct":
        return None, None

    candidate: Optional[str] = None
    if lowered == "auto":
        for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            val = (os.environ.get(var) or "").strip()
            if val:
                candidate = val
                break
        if not candidate:
            try:
                sys_proxies = urllib.request.getproxies()
            except Exception:
                sys_proxies = {}
            for key in ("https", "http", "all"):
                val = (sys_proxies.get(key) or "").strip()
                if val:
                    candidate = val
                    break
    else:
        candidate = policy

    if not candidate:
        return None, None

    candidate = _normalize_proxy_url(candidate)
    if not candidate:
        return None, None

    if _is_socks_proxy(candidate) and not _has_socksio():
        fallback_http = _first_http_proxy_from_env()
        if fallback_http:
            return (
                fallback_http,
                f"socksio is not installed for {candidate}; falling back to HTTP proxy {fallback_http}",
            )
        return (
            None,
            f"socksio is not installed for {candidate}; falling back to direct connection",
        )

    return candidate, None


def _effective_timeout(cfg: Optional[Config], timeout: Optional[float]) -> float:
    if timeout is not None:
        return float(timeout)
    if cfg is not None:
        return float(cfg.network.request_timeout_s)
    return 30.0


def make_httpx_client(
    url: str = "",
    cfg: Optional[Config] = None,
    *,
    bypass: Optional[bool] = None,
    timeout: Optional[float] = None,
    follow_redirects: bool = True,
    **kwargs: Any,
) -> httpx.Client:
    """Create a synchronous ``httpx.Client`` honoring Clash publisher bypass rules."""
    do_bypass = bypass if bypass is not None else (bool(url) and should_bypass_proxy(url, cfg))
    eff_timeout = _effective_timeout(cfg, timeout)
    if do_bypass:
        return httpx.Client(
            trust_env=False,
            proxy=None,
            timeout=eff_timeout,
            follow_redirects=follow_redirects,
            **kwargs,
        )
    proxy_url, _ = resolve_api_proxy(cfg)
    return httpx.Client(
        trust_env=False,
        proxy=proxy_url,
        timeout=eff_timeout,
        follow_redirects=follow_redirects,
        **kwargs,
    )


def make_async_httpx_client(
    url: str = "",
    cfg: Optional[Config] = None,
    *,
    bypass: Optional[bool] = None,
    timeout: Optional[float] = None,
    follow_redirects: bool = True,
    **kwargs: Any,
) -> httpx.AsyncClient:
    """Create an async ``httpx.AsyncClient`` honoring Clash publisher bypass rules."""
    do_bypass = bypass if bypass is not None else (bool(url) and should_bypass_proxy(url, cfg))
    eff_timeout = _effective_timeout(cfg, timeout)
    if do_bypass:
        return httpx.AsyncClient(
            trust_env=False,
            proxy=None,
            timeout=eff_timeout,
            follow_redirects=follow_redirects,
            **kwargs,
        )
    proxy_url, _ = resolve_api_proxy(cfg)
    return httpx.AsyncClient(
        trust_env=False,
        proxy=proxy_url,
        timeout=eff_timeout,
        follow_redirects=follow_redirects,
        **kwargs,
    )


def make_urllib_opener(
    url: str = "",
    cfg: Optional[Config] = None,
    *,
    bypass: Optional[bool] = None,
) -> urllib.request.OpenerDirector:
    """Build a ``urllib.request`` opener that bypasses proxy for academic publishers."""
    do_bypass = bypass if bypass is not None else (bool(url) and should_bypass_proxy(url, cfg))
    if do_bypass:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))

    proxy_url, _ = resolve_api_proxy(cfg)
    if proxy_url is None:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    if _is_socks_proxy(proxy_url):
        # stdlib urllib does not support SOCKS proxies natively
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
    )


__all__ = [
    "DEFAULT_PUBLISHER_BYPASS_DOMAINS",
    "NON_BYPASSED_API_DOMAINS",
    "build_chromium_proxy_bypass_list",
    "build_no_proxy_env",
    "extract_host",
    "get_bypass_domains",
    "make_async_httpx_client",
    "make_httpx_client",
    "make_urllib_opener",
    "resolve_api_proxy",
    "should_bypass_proxy",
]
