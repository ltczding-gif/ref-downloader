"""Offline tests for ref_downloader.network proxy bypass and routing."""

from __future__ import annotations

import urllib.request

import pytest

from ref_downloader import network
from ref_downloader.config import Config, InstitutionConfig, NetworkConfig
from ref_downloader.network import (
    NON_BYPASSED_API_DOMAINS,
    build_chromium_proxy_bypass_list,
    build_no_proxy_env,
    make_async_httpx_client,
    make_httpx_client,
    make_urllib_opener,
    resolve_api_proxy,
    should_bypass_proxy,
)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.sciencedirect.com/science/article/pii/S0378775318300011",
        "https://pdf.sciencedirectassets.com/12345/main.pdf",
        "https://onlinelibrary.wiley.com/doi/pdfdirect/10.1002/adma.202000001",
        "https://pubs.acs.org/doi/pdf/10.1021/jacs.5c05017",
        "https://pubs.rsc.org/en/content/articlepdf/2013/ee/c3ee41234a",
        "https://link.springer.com/content/pdf/10.1007/s12274-020-0001-1.pdf",
        "https://www.nature.com/articles/s41586-024-00001-1.pdf",
        "https://iopscience.iop.org/article/10.1088/1361-6528/ab1234/pdf",
        "https://ieeexplore.ieee.org/stamp/stamp.jsp?arnumber=1234567",
        "https://journals.aps.org/prl/pdf/10.1103/PhysRevLett.120.010101",
        "https://www.science.org/doi/pdf/10.1126/science.abc1234",
        "https://academic.oup.com/nsr/article-pdf/10/1/nwac001/12345/nwac001.pdf",
        "https://doi.org/10.1021/jacs.5c05017",
    ],
)
def test_should_bypass_proxy_for_academic_publishers(url: str):
    cfg = Config()
    assert should_bypass_proxy(url, cfg) is True


@pytest.mark.parametrize("api_domain", NON_BYPASSED_API_DOMAINS)
def test_non_bypassed_apis_do_not_bypass(api_domain: str):
    cfg = Config()
    assert should_bypass_proxy(f"https://{api_domain}/works/10.1021/test", cfg) is False


def test_bypass_includes_institution_auth_hosts_and_extra_domains():
    cfg = Config(
        institution=InstitutionConfig(auth_hosts=["sso.example-uni.edu"]),
        network=NetworkConfig(extra_bypass_domains=["campus-repo.example.org"]),
    )
    assert should_bypass_proxy("https://sso.example-uni.edu/login", cfg) is True
    assert should_bypass_proxy("https://sub.campus-repo.example.org/file.pdf", cfg) is True

    # Disabling bypass turns off publisher & institution bypass (localhost still direct)
    cfg.network.bypass_clash_for_publishers = False
    assert should_bypass_proxy("https://pubs.acs.org/doi/10.1021/x", cfg) is False
    assert should_bypass_proxy("https://sso.example-uni.edu/login", cfg) is False
    assert should_bypass_proxy("http://127.0.0.1:8080/health", cfg) is True


def test_build_chromium_proxy_bypass_list_emits_apex_and_wildcard():
    cfg = Config(
        network=NetworkConfig(
            publisher_bypass_domains=["sciencedirect.com", "acs.org"],
            extra_bypass_domains=["custom.edu"],
        ),
        institution=InstitutionConfig(auth_hosts=["idp.custom.edu"]),
    )
    raw = build_chromium_proxy_bypass_list(cfg)
    tokens = raw.split(";")
    for domain in ("sciencedirect.com", "acs.org", "custom.edu", "idp.custom.edu"):
        assert domain in tokens
        assert f"*.{domain}" in tokens

    cfg.network.bypass_clash_for_publishers = False
    assert build_chromium_proxy_bypass_list(cfg) == ""


def test_build_no_proxy_env_merges_existing_deduplicated():
    cfg = Config(network=NetworkConfig(publisher_bypass_domains=["acs.org", "rsc.org"]))
    no_proxy = build_no_proxy_env(cfg, existing="internal.local,ACS.ORG")
    parts = [p.strip() for p in no_proxy.split(",")]
    assert "localhost" in parts
    assert "127.0.0.1" in parts
    assert "internal.local" in parts
    assert "rsc.org" in parts
    # Deduplicated case-insensitively
    assert sum(1 for p in parts if p.lower() == "acs.org") == 1


def test_resolve_api_proxy_policies_and_socks_guard(monkeypatch):
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})

    # Direct policy
    cfg_direct = Config(network=NetworkConfig(api_proxy="direct"))
    assert resolve_api_proxy(cfg_direct) == (None, None)

    # Explicit HTTP proxy
    cfg_explicit = Config(network=NetworkConfig(api_proxy="http://127.0.0.1:7897"))
    assert resolve_api_proxy(cfg_explicit) == ("http://127.0.0.1:7897", None)

    # Auto reads env proxy
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7897")
    cfg_auto = Config(network=NetworkConfig(api_proxy="auto"))
    assert resolve_api_proxy(cfg_auto) == ("http://127.0.0.1:7897", None)

    # SOCKS5 without socksio falls back cleanly with warning instead of crashing
    monkeypatch.setattr(network, "_has_socksio", lambda: False)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7897")
    cfg_socks = Config(network=NetworkConfig(api_proxy="socks5://127.0.0.1:7898"))
    proxy_url, warning = resolve_api_proxy(cfg_socks)
    assert proxy_url == "http://127.0.0.1:7897"
    assert warning is not None and "socksio" in warning

    # SOCKS5 without any HTTP fallback falls back to direct
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    proxy_url2, warning2 = resolve_api_proxy(cfg_socks)
    assert proxy_url2 is None
    assert warning2 is not None and "direct" in warning2


def test_httpx_clients_and_urllib_opener_respect_bypass(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7897")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7897")
    cfg = Config(network=NetworkConfig(api_proxy="http://127.0.0.1:7897"))

    # Publisher URL -> direct (trust_env=False, no proxy mounts)
    with make_httpx_client("https://pubs.acs.org/doi/pdf/10.1021/test", cfg) as pub_client:
        assert pub_client.trust_env is False
        assert list(pub_client._mounts.keys()) == []

    # API URL -> uses configured proxy
    with make_httpx_client("https://api.crossref.org/works/10.1021/test", cfg) as api_client:
        assert api_client.trust_env is False
        assert len(api_client._mounts) > 0

    # Async client bypass check
    async def _check_async():
        async with make_async_httpx_client("https://www.sciencedirect.com/science/article/pii/S1", cfg) as async_pub:
            assert async_pub.trust_env is False
            assert list(async_pub._mounts.keys()) == []

    import asyncio

    asyncio.run(_check_async())

    # urllib opener omits ProxyHandler for bypassed domains (unlike default build_opener) and attaches proxy for APIs
    pub_opener = make_urllib_opener("https://onlinelibrary.wiley.com/doi/10.1002/test", cfg)
    pub_proxy_handlers = [h for h in pub_opener.handlers if isinstance(h, urllib.request.ProxyHandler)]
    assert pub_proxy_handlers == []

    api_opener = make_urllib_opener("https://api.openalex.org/works", cfg)
    api_proxy_handlers = [h for h in api_opener.handlers if isinstance(h, urllib.request.ProxyHandler)]
    assert api_proxy_handlers and api_proxy_handlers[0].proxies.get("https") == "http://127.0.0.1:7897"
