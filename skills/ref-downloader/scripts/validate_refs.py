#!/usr/bin/env python3
"""Thin wrapper delegating DOI validation & publisher detection to ``ref_downloader.pipeline.validate``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
if len(_SCRIPTS_DIR.parents) > 2:
    _REPO_SRC = _SCRIPTS_DIR.parents[2] / "src"
    if _REPO_SRC.is_dir() and str(_REPO_SRC) not in sys.path:
        sys.path.insert(0, str(_REPO_SRC))

from _config import load_config, user_agent_from, warn_if_placeholder_mailto  # noqa: E402
from ref_downloader.models import extract_year, make_label  # noqa: E402
from ref_downloader.pipeline.validate import (  # noqa: E402
    CROSSREF_MEMBER_MAP,
    JOURNAL_PUBLISHER_MAP,
    JOURNAL_SHORT,
    PUBLISHER_MAP,
    detect_platform,
    detect_publisher,
    fetch_metadata,
    publisher_strategy,
    resolve_input,
    shorten_journal,
    validate_one,
    validate_references,
)
from ref_downloader.state import atomic_write_text  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Validate DOIs and enrich metadata into refs_validated.json.")
    parser.add_argument("target", help="Project directory name/path or path to refs_raw.json")
    parser.add_argument("--config", default="", help="Path to alternate TOML config file.")
    parser.add_argument("--no-oa", action="store_true", help="Disable OA metadata enrichment.")
    parser.add_argument("--yes", action="store_true", help="Accepted for pipeline flag consistency.")
    parser.add_argument("--auto", action="store_true", help="Accepted for pipeline flag consistency.")
    parser.add_argument("--fail-fast", action="store_true", help="Accepted for pipeline flag consistency.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    return parser


def main(argv: Optional[list[str]] = None) -> None:
    args = build_parser().parse_args(argv)
    config_path = Path(args.config) if args.config else None
    cfg = load_config(config_path)
    if not args.json:
        warn_if_placeholder_mailto(cfg)

    try:
        project_dir, raw_path, validated_path = resolve_input(args.target)
    except FileNotFoundError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)

    raw_data = json.loads(raw_path.read_text(encoding="utf-8"))
    existing = json.loads(validated_path.read_text(encoding="utf-8")) if validated_path.exists() else None
    output = validate_references(
        raw_data,
        cfg=cfg,
        existing_validated=existing,
        enrich_oa=(not args.no_oa) and cfg.oa.enabled,
    )
    atomic_write_text(validated_path, json.dumps(output, ensure_ascii=False, indent=2) + "\n")

    if args.json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "project_dir": str(project_dir),
                    "validated_path": str(validated_path),
                    "summary": output.get("summary", {}),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        s = output.get("summary", {})
        print(
            f"Validated: total={s.get('total', 0)} verified={s.get('verified', 0)} "
            f"failed={s.get('failed', 0)} no_doi={s.get('no_doi', 0)} -> {validated_path}"
        )


__all__ = [
    "CROSSREF_MEMBER_MAP",
    "JOURNAL_PUBLISHER_MAP",
    "JOURNAL_SHORT",
    "PUBLISHER_MAP",
    "detect_platform",
    "detect_publisher",
    "extract_year",
    "fetch_metadata",
    "main",
    "make_label",
    "publisher_strategy",
    "resolve_input",
    "shorten_journal",
    "validate_one",
    "validate_references",
]

if __name__ == "__main__":
    main()
