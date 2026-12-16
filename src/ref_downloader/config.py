"""Layered TOML + environment variable configuration loader and writer.

Resolution order (highest priority last — later overrides earlier):
    1. Built-in defaults
    2. example_toml (committed defaults in skills/ref-downloader/config.example.toml)
    3. local_toml (gitignored config.local.toml or user config dir)
    4. REF_DOWNLOADER_CONFIG env var
    5. explicit_path arg (--config CLI flag)
    6. Per-field REF_DOWNLOADER_* environment variables
"""

from __future__ import annotations

import os
import sys
import threading
import tomllib
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, List, Optional

from ref_downloader import APP_NAME, __version__

PLACEHOLDER_MAILTO = "your.email@example.com"

# Curated academic publisher domain suffixes bypassed from Clash / HTTP proxies by default.
DEFAULT_PUBLISHER_BYPASS_DOMAINS: tuple[str, ...] = (
    "sciencedirect.com",
    "sciencedirectassets.com",
    "els-cdn.com",
    "elsevier.com",
    "linkinghub.elsevier.com",
    "wiley.com",
    "onlinelibrary.wiley.com",
    "literatumonline.com",
    "acs.org",
    "pubs.acs.org",
    "rsc.org",
    "pubs.rsc.org",
    "springer.com",
    "link.springer.com",
    "static-content.springer.com",
    "springernature.com",
    "biomedcentral.com",
    "nature.com",
    "iop.org",
    "iopscience.iop.org",
    "aip.org",
    "pubs.aip.org",
    "ieee.org",
    "ieeexplore.ieee.org",
    "aps.org",
    "journals.aps.org",
    "science.org",
    "www.science.org",
    "pnas.org",
    "tandfonline.com",
    "oup.com",
    "academic.oup.com",
    "cambridge.org",
    "sagepub.com",
    "acm.org",
    "dl.acm.org",
    "asce.org",
    "ascelibrary.org",
    "optica.org",
    "opg.optica.org",
    "spiedigitallibrary.org",
    "asme.org",
    "annualreviews.org",
    "beilstein-journals.org",
    "chinesechemsoc.org",
    "scichina.com",
    "sciengine.com",
    "mdpi.com",
    "mdpi-res.com",
    "frontiersin.org",
    "plos.org",
    "elifesciences.org",
    "degruyter.com",
    "worldscientific.com",
    "kps.or.kr",
    "doi.org",
    "dx.doi.org",
    "cell.com",
    "thelancet.com",
    "keaipublishing.com",
    "cnki.net",
    "wanfangdata.com.cn",
    "sioc-journal.cn",
    "silverchair.com",
    "silverchair-cdn.com",
    "biorxiv.org",
    "medrxiv.org",
    "chemrxiv.org",
    "royalsocietypublishing.org",
    "magtech.com.cn",
    "journal.hep.com.cn",
)


def _discover_skill_dir() -> Path:
    """Locate `<repo>/skills/ref-downloader` when running from source/editable install."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "skills" / "ref-downloader"
        if candidate.is_dir():
            return candidate
    return here.parent


def _user_config_dir() -> Path:
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "ref-downloader"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "ref-downloader"
    return Path.home() / ".config" / "ref-downloader"


_SKILL_DIR = _discover_skill_dir()
DEFAULT_EXAMPLE_TOML = _SKILL_DIR / "config.example.toml"
DEFAULT_LOCAL_TOML = _SKILL_DIR / "config.local.toml"


@dataclass
class CrossrefConfig:
    mailto: str = PLACEHOLDER_MAILTO


@dataclass
class ZoteroConfig:
    db_path: str = ""
    storage_dir: str = ""
    # Base directory for linked files stored as ``attachments:<relative>`` (Zotero
    # "Linked Attachment Base Directory"). Empty = auto-detect from Zotero prefs.js.
    base_attachment_path: str = ""


@dataclass
class BrowserConfig:
    backend: str = "auto"  # auto | edge | cloak
    edge_profile_dir: str = ""
    use_default_edge_profile: bool = False
    cdp_url: str = ""
    disable_extensions: bool = False
    cloak_profile_dir: str = ""
    cloak_humanize: bool = True
    cloak_human_preset: str = "default"
    cloak_proxy: str = ""
    cloak_geoip: bool = False


@dataclass
class InstitutionConfig:
    auth_hosts: List[str] = field(default_factory=list)
    auth_url_fragments: List[str] = field(default_factory=list)
    auth_page_titles: List[str] = field(default_factory=list)
    auth_loading_titles: List[str] = field(default_factory=list)
    ignored_access_dois: List[str] = field(default_factory=list)


@dataclass
class UserConfig:
    verified_no_si_dois: List[str] = field(default_factory=list)


@dataclass
class NetworkConfig:
    bypass_clash_for_publishers: bool = True
    api_proxy: str = "auto"  # auto | direct | http(s)://...
    publisher_bypass_domains: List[str] = field(
        default_factory=lambda: list(DEFAULT_PUBLISHER_BYPASS_DOMAINS)
    )
    extra_bypass_domains: List[str] = field(default_factory=list)
    request_timeout_s: float = 30.0


@dataclass
class OAConfig:
    enabled: bool = True
    allow_accepted_version: bool = True
    verify_pdf_metadata: bool = True
    max_concurrency: int = 6


@dataclass
class OutputConfig:
    default_layout: str = "split-si"  # split-si | per-paper | flat
    download_si: bool = True


@dataclass
class GrobidConfig:
    url: str = ""


@dataclass
class Config:
    crossref: CrossrefConfig = field(default_factory=CrossrefConfig)
    zotero: ZoteroConfig = field(default_factory=ZoteroConfig)
    browser: BrowserConfig = field(default_factory=BrowserConfig)
    institution: InstitutionConfig = field(default_factory=InstitutionConfig)
    user: UserConfig = field(default_factory=UserConfig)
    network: NetworkConfig = field(default_factory=NetworkConfig)
    oa: OAConfig = field(default_factory=OAConfig)
    output: OutputConfig = field(default_factory=OutputConfig)
    grobid: GrobidConfig = field(default_factory=GrobidConfig)
    source_files: List[str] = field(default_factory=list)


def _load_toml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        print(
            f"ERROR: Failed to parse TOML config file:\n  {path}\n  {e}",
            file=sys.stderr,
        )
        sys.exit(2)


def _merge_dict(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_dict(merged[key], value)
        else:
            merged[key] = value
    return merged


def _coerce_section(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key, {})
    if value is None:
        return {}
    if not isinstance(value, dict):
        print(
            f"WARNING: config section [{key}] is {type(value).__name__}, expected a table; ignoring.",
            file=sys.stderr,
        )
        return {}
    return value


def _coerce_str_list(section: dict[str, Any], key: str, section_name: str) -> List[str]:
    raw = section.get(key, []) or []
    if not isinstance(raw, list):
        print(
            f"WARNING: config field [{section_name}].{key} is {type(raw).__name__}, expected a list; ignoring.",
            file=sys.stderr,
        )
        return []
    out: List[str] = []
    dropped = 0
    for item in raw:
        if isinstance(item, str):
            out.append(item)
        else:
            dropped += 1
    if dropped:
        print(
            f"WARNING: config field [{section_name}].{key} had {dropped} non-string entries; ignored.",
            file=sys.stderr,
        )
    return out


def _parse_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if not text:
        return default
    return text in ("1", "true", "yes", "on")


def _parse_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _build_from_dict(data: dict[str, Any], source_files: List[str]) -> Config:
    crossref = _coerce_section(data, "crossref")
    zotero = _coerce_section(data, "zotero")
    browser = _coerce_section(data, "browser")
    institution = _coerce_section(data, "institution")
    user = _coerce_section(data, "user")
    network = _coerce_section(data, "network")
    oa = _coerce_section(data, "oa")
    output = _coerce_section(data, "output")
    grobid = _coerce_section(data, "grobid")

    bypass_domains = _coerce_str_list(network, "publisher_bypass_domains", "network")
    if not bypass_domains:
        bypass_domains = list(DEFAULT_PUBLISHER_BYPASS_DOMAINS)

    backend_raw = str(browser.get("backend", "auto")).strip().lower()
    if backend_raw == "cloakbrowser":
        backend_raw = "cloak"
    if backend_raw not in ("auto", "edge", "cloak"):
        backend_raw = "auto"

    preset_raw = str(browser.get("cloak_human_preset", "default")).strip().lower()
    if preset_raw not in ("default", "careful"):
        preset_raw = "default"

    layout_raw = str(output.get("default_layout", "split-si")).strip().lower()
    if layout_raw not in ("split-si", "per-paper", "flat"):
        layout_raw = "split-si"

    return Config(
        crossref=CrossrefConfig(
            mailto=str(crossref.get("mailto", PLACEHOLDER_MAILTO)),
        ),
        zotero=ZoteroConfig(
            db_path=str(zotero.get("db_path", "")),
            storage_dir=str(zotero.get("storage_dir", "")),
            base_attachment_path=str(zotero.get("base_attachment_path", "")),
        ),
        browser=BrowserConfig(
            backend=backend_raw,
            edge_profile_dir=str(browser.get("edge_profile_dir", "")),
            use_default_edge_profile=_parse_bool(browser.get("use_default_edge_profile"), False),
            cdp_url=str(browser.get("cdp_url", "")),
            disable_extensions=_parse_bool(browser.get("disable_extensions"), False),
            cloak_profile_dir=str(browser.get("cloak_profile_dir", "")),
            cloak_humanize=_parse_bool(browser.get("cloak_humanize"), True),
            cloak_human_preset=preset_raw,
            cloak_proxy=str(browser.get("cloak_proxy", "")),
            cloak_geoip=_parse_bool(browser.get("cloak_geoip"), False),
        ),
        institution=InstitutionConfig(
            auth_hosts=_coerce_str_list(institution, "auth_hosts", "institution"),
            auth_url_fragments=_coerce_str_list(institution, "auth_url_fragments", "institution"),
            auth_page_titles=_coerce_str_list(institution, "auth_page_titles", "institution"),
            auth_loading_titles=_coerce_str_list(institution, "auth_loading_titles", "institution"),
            ignored_access_dois=_coerce_str_list(institution, "ignored_access_dois", "institution"),
        ),
        user=UserConfig(
            verified_no_si_dois=_coerce_str_list(user, "verified_no_si_dois", "user"),
        ),
        network=NetworkConfig(
            bypass_clash_for_publishers=_parse_bool(network.get("bypass_clash_for_publishers"), True),
            api_proxy=str(network.get("api_proxy", "auto")).strip() or "auto",
            publisher_bypass_domains=bypass_domains,
            extra_bypass_domains=_coerce_str_list(network, "extra_bypass_domains", "network"),
            request_timeout_s=max(1.0, _parse_float(network.get("request_timeout_s"), 30.0)),
        ),
        oa=OAConfig(
            enabled=_parse_bool(oa.get("enabled"), True),
            allow_accepted_version=_parse_bool(oa.get("allow_accepted_version"), True),
            verify_pdf_metadata=_parse_bool(oa.get("verify_pdf_metadata"), True),
            max_concurrency=max(1, _parse_int(oa.get("max_concurrency"), 6)),
        ),
        output=OutputConfig(
            default_layout=layout_raw,
            download_si=_parse_bool(output.get("download_si"), True),
        ),
        grobid=GrobidConfig(
            url=str(grobid.get("url", "")).strip(),
        ),
        source_files=source_files,
    )


def _apply_env_overrides(cfg: Config) -> Config:
    mailto = os.environ.get("REF_DOWNLOADER_MAILTO")
    zotero_db = os.environ.get("REF_DOWNLOADER_ZOTERO_DB")
    zotero_storage = os.environ.get("REF_DOWNLOADER_ZOTERO_STORAGE_DIR")
    zotero_base = os.environ.get("REF_DOWNLOADER_ZOTERO_BASE_ATTACHMENT_PATH")
    edge = os.environ.get("REF_DOWNLOADER_EDGE_PROFILE")
    if edge is None:
        edge = os.environ.get("REF_DOWNLOADER_EDGE_USER_DATA")
    use_default_edge = os.environ.get("REF_DOWNLOADER_USE_DEFAULT_EDGE_PROFILE")
    cdp_url = os.environ.get("REF_DOWNLOADER_CDP_URL")
    browser_backend = os.environ.get("REF_DOWNLOADER_BROWSER")
    disable_ext = os.environ.get("REF_DOWNLOADER_DISABLE_EXTENSIONS")
    cloak_profile = os.environ.get("REF_DOWNLOADER_CLOAK_PROFILE")
    cloak_humanize = os.environ.get("REF_DOWNLOADER_CLOAK_HUMANIZE")
    cloak_preset = os.environ.get("REF_DOWNLOADER_CLOAK_HUMAN_PRESET")
    cloak_proxy = os.environ.get("REF_DOWNLOADER_CLOAK_PROXY")
    cloak_geoip = os.environ.get("REF_DOWNLOADER_CLOAK_GEOIP")
    api_proxy = os.environ.get("REF_DOWNLOADER_API_PROXY")
    bypass_clash = os.environ.get("REF_DOWNLOADER_BYPASS_CLASH")
    oa_enabled = os.environ.get("REF_DOWNLOADER_OA_ENABLED")
    output_layout = os.environ.get("REF_DOWNLOADER_OUTPUT_LAYOUT")
    grobid_url = os.environ.get("REF_DOWNLOADER_GROBID_URL")

    if mailto:
        cfg = replace(cfg, crossref=replace(cfg.crossref, mailto=mailto))
    if zotero_db is not None:
        cfg = replace(cfg, zotero=replace(cfg.zotero, db_path=zotero_db))
    if zotero_storage is not None:
        cfg = replace(cfg, zotero=replace(cfg.zotero, storage_dir=zotero_storage))
    if zotero_base is not None:
        cfg = replace(cfg, zotero=replace(cfg.zotero, base_attachment_path=zotero_base))
    if edge is not None:
        cfg = replace(cfg, browser=replace(cfg.browser, edge_profile_dir=edge))
    if use_default_edge is not None:
        cfg = replace(
            cfg,
            browser=replace(cfg.browser, use_default_edge_profile=_parse_bool(use_default_edge, False)),
        )
    if cdp_url is not None:
        cfg = replace(cfg, browser=replace(cfg.browser, cdp_url=cdp_url.strip()))
    if browser_backend is not None:
        b = browser_backend.strip().lower()
        if b == "cloakbrowser":
            b = "cloak"
        if b in ("auto", "edge", "cloak"):
            cfg = replace(cfg, browser=replace(cfg.browser, backend=b))
    if disable_ext is not None:
        cfg = replace(
            cfg,
            browser=replace(cfg.browser, disable_extensions=_parse_bool(disable_ext, False)),
        )
    if cloak_profile is not None:
        cfg = replace(cfg, browser=replace(cfg.browser, cloak_profile_dir=cloak_profile))
    if cloak_humanize is not None:
        cfg = replace(
            cfg,
            browser=replace(cfg.browser, cloak_humanize=_parse_bool(cloak_humanize, True)),
        )
    if cloak_preset is not None:
        p = cloak_preset.strip().lower()
        if p in ("default", "careful"):
            cfg = replace(cfg, browser=replace(cfg.browser, cloak_human_preset=p))
    if cloak_proxy is not None:
        cfg = replace(cfg, browser=replace(cfg.browser, cloak_proxy=cloak_proxy.strip()))
    if cloak_geoip is not None:
        cfg = replace(
            cfg,
            browser=replace(cfg.browser, cloak_geoip=_parse_bool(cloak_geoip, False)),
        )
    if api_proxy is not None:
        cfg = replace(cfg, network=replace(cfg.network, api_proxy=api_proxy.strip() or "auto"))
    if bypass_clash is not None:
        cfg = replace(
            cfg,
            network=replace(cfg.network, bypass_clash_for_publishers=_parse_bool(bypass_clash, True)),
        )
    if oa_enabled is not None:
        cfg = replace(cfg, oa=replace(cfg.oa, enabled=_parse_bool(oa_enabled, True)))
    if output_layout is not None:
        lay = output_layout.strip().lower()
        if lay in ("split-si", "per-paper", "flat"):
            cfg = replace(cfg, output=replace(cfg.output, default_layout=lay))
    if grobid_url is not None:
        cfg = replace(cfg, grobid=replace(cfg.grobid, url=grobid_url.strip()))
    return cfg


def load_config(
    explicit_path: Optional[Path] = None,
    *,
    example_toml: Optional[Path] = None,
    local_toml: Optional[Path] = None,
) -> Config:
    """Load config from TOML files + env vars and return a Config dataclass."""
    chain: List[Path] = []

    resolved_example = example_toml if example_toml is not None else DEFAULT_EXAMPLE_TOML
    if resolved_example:
        chain.append(Path(resolved_example))

    if local_toml is not None:
        if Path(local_toml).exists():
            chain.append(Path(local_toml))
    else:
        if DEFAULT_LOCAL_TOML.exists():
            chain.append(DEFAULT_LOCAL_TOML)
        else:
            user_local = _user_config_dir() / "config.local.toml"
            if user_local.exists():
                chain.append(user_local)

    env_path = os.environ.get("REF_DOWNLOADER_CONFIG")
    if env_path:
        chain.append(Path(env_path).expanduser())
    if explicit_path:
        chain.append(Path(explicit_path).expanduser())

    merged: dict[str, Any] = {}
    used: List[str] = []
    for path in chain:
        if not path.exists():
            continue
        data = _load_toml(path)
        merged = _merge_dict(merged, data)
        used.append(str(path))

    cfg = _build_from_dict(merged, used)
    cfg = _apply_env_overrides(cfg)
    return cfg


def default_local_config_path() -> Path:
    """Return the default writable path for config.local.toml."""
    if DEFAULT_LOCAL_TOML.parent.exists() and DEFAULT_EXAMPLE_TOML.exists():
        return DEFAULT_LOCAL_TOML
    return _user_config_dir() / "config.local.toml"


def _toml_escape_str(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\b", "\\b")
        .replace("\t", "\\t")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"'


def _toml_format_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return _toml_escape_str(value)
    if isinstance(value, (list, tuple)):
        if not value:
            return "[]"
        items = ", ".join(_toml_format_value(item) for item in value)
        return f"[{items}]"
    raise TypeError(f"Unsupported TOML value type: {type(value).__name__}")


def _dump_toml(data: dict[str, Any]) -> str:
    lines: list[str] = []
    top_scalars = [(k, v) for k, v in data.items() if not isinstance(v, dict) and v is not None]
    tables = [(k, v) for k, v in data.items() if isinstance(v, dict)]

    for key, val in top_scalars:
        lines.append(f"{key} = {_toml_format_value(val)}")
    if top_scalars and tables:
        lines.append("")

    for idx, (section, table) in enumerate(tables):
        if idx > 0:
            lines.append("")
        lines.append(f"[{section}]")
        for k, v in table.items():
            if v is None:
                continue
            if isinstance(v, dict):
                lines.append("")
                lines.append(f"[{section}.{k}]")
                for sub_k, sub_v in v.items():
                    if sub_v is not None:
                        lines.append(f"{sub_k} = {_toml_format_value(sub_v)}")
            else:
                lines.append(f"{k} = {_toml_format_value(v)}")
    return "\n".join(lines) + "\n"


_CONFIG_WRITE_LOCK = threading.RLock()


def save_local_config(
    updates: dict[str, Any],
    target_path: Optional[Path] = None,
) -> Path:
    """Deep-merge *updates* into local TOML config and write atomically."""
    dest = Path(target_path).expanduser() if target_path is not None else default_local_config_path()
    with _CONFIG_WRITE_LOCK:
        dest.parent.mkdir(parents=True, exist_ok=True)

        existing: dict[str, Any] = {}
        if dest.exists():
            with open(dest, "rb") as f:
                existing = tomllib.load(f)

        merged = _merge_dict(existing, updates)
        serialized = _dump_toml(merged)
        # Verify round-trip validity before replacing target
        tomllib.loads(serialized)

        tmp_path = dest.with_name(f".{dest.name}.tmp.{os.getpid()}.{threading.get_ident()}")
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write(serialized)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, dest)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        return dest


def config_to_dict(cfg: Config) -> dict[str, Any]:
    """Serialize Config dataclass tree to a plain JSON/TOML-friendly dict."""
    return asdict(cfg)


def resolve_edge_profile_dir(cfg: Config) -> Path:
    """Resolve the Edge user-data directory, preferring an isolated profile by default."""
    explicit = (cfg.browser.edge_profile_dir or "").strip()
    if explicit:
        return Path(os.path.expandvars(explicit)).expanduser()

    if cfg.browser.use_default_edge_profile:
        if sys.platform == "win32":
            local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
            return Path(local_app) / "Microsoft" / "Edge" / "User Data"
        if sys.platform == "darwin":
            return Path.home() / "Library" / "Application Support" / "Microsoft Edge"
        return Path.home() / ".config" / "microsoft-edge"

    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local_app) / "ref-downloader" / "edge-profile"
    return Path.home() / ".local" / "share" / "ref-downloader" / "edge-profile"


def resolve_cloak_profile_dir(cfg: Config) -> Path:
    """Resolve persistent profile directory for optional CloakBrowser."""
    explicit = (cfg.browser.cloak_profile_dir or "").strip()
    if explicit:
        return Path(os.path.expandvars(explicit)).expanduser()
    return Path.home() / ".local" / "cloakbrowser" / "profiles" / "ref-downloader"


def is_fail_fast_env() -> bool:
    """Return True if REF_DOWNLOADER_FAIL_FAST environment variable is enabled."""
    return _parse_bool(os.environ.get("REF_DOWNLOADER_FAIL_FAST"), False)


def user_agent_from(cfg: Config, app: Optional[str] = None) -> str:
    """Build the Crossref polite-pool User-Agent string."""
    if app is None:
        app = f"{APP_NAME}/{__version__}"
    return f"{app} (mailto:{cfg.crossref.mailto})"


def warn_if_placeholder_mailto(cfg: Config) -> None:
    if cfg.crossref.mailto == PLACEHOLDER_MAILTO:
        cfg_path = default_local_config_path()
        print(
            "WARNING: crossref.mailto is the placeholder. "
            f"Edit {cfg_path} (copy from config.example.toml) or set "
            "REF_DOWNLOADER_MAILTO to enter the Crossref polite pool.",
            file=sys.stderr,
        )


__all__ = [
    "APP_NAME",
    "BrowserConfig",
    "Config",
    "CrossrefConfig",
    "DEFAULT_EXAMPLE_TOML",
    "DEFAULT_LOCAL_TOML",
    "DEFAULT_PUBLISHER_BYPASS_DOMAINS",
    "GrobidConfig",
    "InstitutionConfig",
    "NetworkConfig",
    "OAConfig",
    "OutputConfig",
    "PLACEHOLDER_MAILTO",
    "UserConfig",
    "ZoteroConfig",
    "__version__",
    "config_to_dict",
    "default_local_config_path",
    "is_fail_fast_env",
    "load_config",
    "resolve_cloak_profile_dir",
    "resolve_edge_profile_dir",
    "save_local_config",
    "user_agent_from",
    "warn_if_placeholder_mailto",
]
