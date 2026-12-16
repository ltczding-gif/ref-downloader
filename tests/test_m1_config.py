"""Offline tests for ref_downloader.config layered TOML/env loading and atomic saving."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

import pytest

from ref_downloader import config as cfg_mod
from ref_downloader.config import (
    DEFAULT_PUBLISHER_BYPASS_DOMAINS,
    PLACEHOLDER_MAILTO,
    load_config,
    resolve_cloak_profile_dir,
    resolve_edge_profile_dir,
    save_local_config,
    user_agent_from,
    warn_if_placeholder_mailto,
)

_ALL_ENV_VARS = (
    "REF_DOWNLOADER_CONFIG",
    "REF_DOWNLOADER_MAILTO",
    "REF_DOWNLOADER_ZOTERO_DB",
    "REF_DOWNLOADER_ZOTERO_STORAGE_DIR",
    "REF_DOWNLOADER_EDGE_PROFILE",
    "REF_DOWNLOADER_EDGE_USER_DATA",
    "REF_DOWNLOADER_USE_DEFAULT_EDGE_PROFILE",
    "REF_DOWNLOADER_CDP_URL",
    "REF_DOWNLOADER_BROWSER",
    "REF_DOWNLOADER_DISABLE_EXTENSIONS",
    "REF_DOWNLOADER_CLOAK_PROFILE",
    "REF_DOWNLOADER_CLOAK_HUMANIZE",
    "REF_DOWNLOADER_CLOAK_HUMAN_PRESET",
    "REF_DOWNLOADER_CLOAK_PROXY",
    "REF_DOWNLOADER_CLOAK_GEOIP",
    "REF_DOWNLOADER_API_PROXY",
    "REF_DOWNLOADER_BYPASS_CLASH",
    "REF_DOWNLOADER_OA_ENABLED",
    "REF_DOWNLOADER_OUTPUT_LAYOUT",
    "REF_DOWNLOADER_GROBID_URL",
    "REF_DOWNLOADER_FAIL_FAST",
)


@pytest.fixture
def clean_env(monkeypatch):
    for var in _ALL_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


def test_layered_resolution_priority_order(monkeypatch, tmp_path, clean_env):
    """Priority order: defaults < example < local < REF_DOWNLOADER_CONFIG < explicit_path < REF_DOWNLOADER_*."""
    example = tmp_path / "example.toml"
    local = tmp_path / "local.toml"
    env_cfg = tmp_path / "env_cfg.toml"
    explicit = tmp_path / "explicit.toml"

    example.write_text(
        '[crossref]\nmailto = "example@org.edu"\n'
        '[network]\napi_proxy = "direct"\nbypass_clash_for_publishers = true\n',
        encoding="utf-8",
    )
    local.write_text(
        '[crossref]\nmailto = "local@org.edu"\n'
        '[browser]\nbackend = "edge"\n',
        encoding="utf-8",
    )
    env_cfg.write_text(
        '[crossref]\nmailto = "envcfg@org.edu"\n'
        '[output]\ndefault_layout = "per-paper"\n',
        encoding="utf-8",
    )
    explicit.write_text(
        '[crossref]\nmailto = "explicit@org.edu"\n'
        '[browser]\nbackend = "cloak"\n',
        encoding="utf-8",
    )

    monkeypatch.setenv("REF_DOWNLOADER_CONFIG", str(env_cfg))
    cfg = load_config(explicit, example_toml=example, local_toml=local)

    assert cfg.crossref.mailto == "explicit@org.edu"
    assert cfg.output.default_layout == "per-paper"
    assert cfg.browser.backend == "cloak"
    assert cfg.network.api_proxy == "direct"
    assert len(cfg.source_files) == 4

    # Per-field env var overrides explicit_path
    monkeypatch.setenv("REF_DOWNLOADER_MAILTO", "fieldenv@org.edu")
    monkeypatch.setenv("REF_DOWNLOADER_BROWSER", "cloakbrowser")
    monkeypatch.setenv("REF_DOWNLOADER_BYPASS_CLASH", "false")
    cfg2 = load_config(explicit, example_toml=example, local_toml=local)
    assert cfg2.crossref.mailto == "fieldenv@org.edu"
    assert cfg2.browser.backend == "cloak"
    assert cfg2.network.bypass_clash_for_publishers is False


def test_edge_profile_env_var_harmonization(monkeypatch, tmp_path, clean_env):
    """REF_DOWNLOADER_EDGE_PROFILE takes precedence over legacy REF_DOWNLOADER_EDGE_USER_DATA."""
    empty = tmp_path / "missing.toml"

    monkeypatch.setenv("REF_DOWNLOADER_EDGE_USER_DATA", str(tmp_path / "legacy_edge"))
    cfg_legacy = load_config(example_toml=empty, local_toml=empty)
    assert cfg_legacy.browser.edge_profile_dir == str(tmp_path / "legacy_edge")

    monkeypatch.setenv("REF_DOWNLOADER_EDGE_PROFILE", str(tmp_path / "new_edge"))
    cfg_new = load_config(example_toml=empty, local_toml=empty)
    assert cfg_new.browser.edge_profile_dir == str(tmp_path / "new_edge")


def test_env_overrides_cover_disable_extensions_and_cloak_and_oa(monkeypatch, tmp_path, clean_env):
    empty = tmp_path / "missing.toml"
    monkeypatch.setenv("REF_DOWNLOADER_DISABLE_EXTENSIONS", "true")
    monkeypatch.setenv("REF_DOWNLOADER_CLOAK_HUMANIZE", "false")
    monkeypatch.setenv("REF_DOWNLOADER_CLOAK_HUMAN_PRESET", "careful")
    monkeypatch.setenv("REF_DOWNLOADER_CLOAK_PROXY", "http://127.0.0.1:7897")
    monkeypatch.setenv("REF_DOWNLOADER_CLOAK_GEOIP", "1")
    monkeypatch.setenv("REF_DOWNLOADER_API_PROXY", "http://127.0.0.1:7897")
    monkeypatch.setenv("REF_DOWNLOADER_OA_ENABLED", "0")
    monkeypatch.setenv("REF_DOWNLOADER_OUTPUT_LAYOUT", "flat")
    monkeypatch.setenv("REF_DOWNLOADER_GROBID_URL", "http://localhost:8070")

    cfg = load_config(example_toml=empty, local_toml=empty)
    assert cfg.browser.disable_extensions is True
    assert cfg.browser.cloak_humanize is False
    assert cfg.browser.cloak_human_preset == "careful"
    assert cfg.browser.cloak_proxy == "http://127.0.0.1:7897"
    assert cfg.browser.cloak_geoip is True
    assert cfg.network.api_proxy == "http://127.0.0.1:7897"
    assert cfg.oa.enabled is False
    assert cfg.output.default_layout == "flat"
    assert cfg.grobid.url == "http://localhost:8070"


def test_default_institution_and_user_lists_are_empty(tmp_path, clean_env):
    """Default config ships zero hardcoded institutional/personal rules."""
    empty = tmp_path / "missing.toml"
    cfg = load_config(example_toml=empty, local_toml=empty)
    assert cfg.institution.auth_hosts == []
    assert cfg.institution.auth_url_fragments == []
    assert cfg.institution.auth_page_titles == []
    assert cfg.institution.auth_loading_titles == []
    assert cfg.institution.ignored_access_dois == []
    assert cfg.user.verified_no_si_dois == []
    assert len(cfg.network.publisher_bypass_domains) == len(DEFAULT_PUBLISHER_BYPASS_DOMAINS)


def test_save_local_config_atomic_deep_merge(tmp_path):
    target = tmp_path / "nested" / "config.local.toml"
    save_local_config(
        {
            "crossref": {"mailto": "first@example.org"},
            "network": {"bypass_clash_for_publishers": True, "extra_bypass_domains": ["my.lib.edu"]},
        },
        target_path=target,
    )
    save_local_config(
        {
            "crossref": {"mailto": "second@example.org"},
            "user": {"verified_no_si_dois": ["10.1021/test1"]},
        },
        target_path=target,
    )

    parsed = tomllib.loads(target.read_text(encoding="utf-8"))
    assert parsed["crossref"]["mailto"] == "second@example.org"
    assert parsed["network"]["bypass_clash_for_publishers"] is True
    assert parsed["network"]["extra_bypass_domains"] == ["my.lib.edu"]
    assert parsed["user"]["verified_no_si_dois"] == ["10.1021/test1"]

    # Ensure no leftover atomic temp files
    leftover = [p for p in target.parent.iterdir() if ".tmp." in p.name]
    assert leftover == []


def test_resolve_edge_and_cloak_profile_dirs(monkeypatch, tmp_path, clean_env):
    empty = tmp_path / "missing.toml"
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
    cfg = load_config(example_toml=empty, local_toml=empty)

    isolated = resolve_edge_profile_dir(cfg)
    assert isolated.parts[-2:] == ("ref-downloader", "edge-profile")

    cfg.browser.use_default_edge_profile = True
    default_edge = resolve_edge_profile_dir(cfg)
    assert "Edge" in str(default_edge)

    cfg.browser.edge_profile_dir = str(tmp_path / "custom-edge")
    assert resolve_edge_profile_dir(cfg) == tmp_path / "custom-edge"

    cloak_default = resolve_cloak_profile_dir(cfg)
    assert cloak_default.parts[-3:] == ("cloakbrowser", "profiles", "ref-downloader")


def test_user_agent_and_placeholder_warning(tmp_path, capsys, clean_env):
    empty = tmp_path / "missing.toml"
    cfg = load_config(example_toml=empty, local_toml=empty)
    assert cfg.crossref.mailto == PLACEHOLDER_MAILTO
    assert f"mailto:{PLACEHOLDER_MAILTO}" in user_agent_from(cfg)

    warn_if_placeholder_mailto(cfg)
    assert "placeholder" in capsys.readouterr().err.lower()

    cfg.crossref.mailto = "researcher@example.edu"
    warn_if_placeholder_mailto(cfg)
    assert capsys.readouterr().err == ""
