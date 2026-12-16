"""Backward-compatible thin wrapper over ``ref_downloader.config``."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional

_HERE = Path(__file__).resolve()
if len(_HERE.parents) > 3:
    _REPO_SRC = _HERE.parents[3] / "src"
    if _REPO_SRC.is_dir() and str(_REPO_SRC) not in sys.path:
        sys.path.insert(0, str(_REPO_SRC))

try:
    from ref_downloader import APP_NAME, __version__  # noqa: E402
    from ref_downloader import config as _core_config  # noqa: E402
    from ref_downloader.config import (  # noqa: E402
        PLACEHOLDER_MAILTO,
        BrowserConfig,
        Config,
        CrossrefConfig,
        GrobidConfig,
        InstitutionConfig,
        NetworkConfig,
        OAConfig,
        OutputConfig,
        UserConfig,
        ZoteroConfig,
        _coerce_section,
        _coerce_str_list,
        user_agent_from,
        warn_if_placeholder_mailto,
    )
except ModuleNotFoundError as exc:
    if exc.name == "ref_downloader" or (exc.name or "").startswith("ref_downloader."):
        raise ModuleNotFoundError(
            "The 'ref_downloader' package is not installed. Install it with:\n"
            "  pip install git+https://github.com/ltczding-gif/ref-downloader.git\n"
            "or from a local clone:\n"
            "  pip install -e ."
        ) from exc
    raise

_SKILL_DIR = Path(__file__).resolve().parent.parent
EXAMPLE_TOML = _SKILL_DIR / "config.example.toml"
LOCAL_TOML = _SKILL_DIR / "config.local.toml"


def load_config(explicit_path: Optional[Path] = None) -> Config:
    """Load config while forwarding module-level EXAMPLE_TOML/LOCAL_TOML overrides."""
    return _core_config.load_config(
        explicit_path,
        example_toml=EXAMPLE_TOML,
        local_toml=LOCAL_TOML,
    )


__all__ = [
    "APP_NAME",
    "BrowserConfig",
    "Config",
    "CrossrefConfig",
    "EXAMPLE_TOML",
    "GrobidConfig",
    "InstitutionConfig",
    "LOCAL_TOML",
    "NetworkConfig",
    "OAConfig",
    "OutputConfig",
    "PLACEHOLDER_MAILTO",
    "UserConfig",
    "ZoteroConfig",
    "__version__",
    "_coerce_section",
    "_coerce_str_list",
    "load_config",
    "user_agent_from",
    "warn_if_placeholder_mailto",
]
