#!/usr/bin/env python3
"""Thin wrapper delegating reference extraction to ``ref_downloader.pipeline.extract``."""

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
from ref_downloader.models import doi_to_project_name, looks_like_doi  # noqa: E402
from ref_downloader.pipeline.extract import (  # noqa: E402
    extract_references as _core_extract_references,
    fetch_crossref,
)
from ref_downloader.pipeline.inputs import resolve_input  # noqa: E402
from ref_downloader.state import atomic_write_text  # noqa: E402


__all__ = [
    "doi_to_project_name",
    "extract_references",
    "fetch_crossref",
    "looks_like_doi",
    "main",
    "resolve_input",
]


def extract_references(
    parent_doi: str,
    user_agent: Optional[str] = None,
    *,
    pdf_path: Optional[Path] = None,
    cfg=None,
) -> dict:
    return _core_extract_references(
        parent_doi,
        user_agent,
        cfg=cfg,
        pdf_path=pdf_path,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Extract reference DOIs via multi-source cascade.")
    parser.add_argument("parent_doi", help="Parent paper DOI (e.g. 10.1021/jacs.5c05017)")
    parser.add_argument("--config", default="", help="Path to alternate TOML config file.")
    parser.add_argument("--pdf-path", default="", help="Optional parent PDF path for local/GROBID fallback.")
    parser.add_argument("--output-dir", default="", help="Optional output project directory override.")
    parser.add_argument("--yes", action="store_true", help="Non-interactive: overwrite refs_raw.json without asking.")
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
    user_agent = user_agent_from(cfg)

    raw_arg = args.parent_doi.strip()
    pdf_path = Path(args.pdf_path).expanduser() if args.pdf_path else None
    arg_path = Path(raw_arg).expanduser()
    if arg_path.is_file() and arg_path.suffix.lower() == ".pdf":
        zdb = Path(cfg.zotero.db_path).expanduser() if (cfg.zotero.db_path or "").strip() else None
        parent_doi, default_out_dir, project_name = resolve_input(
            raw_arg,
            output_dir_arg=args.output_dir,
            zotero_db=zdb,
        )
        if pdf_path is None:
            pdf_path = arg_path.resolve()
        project_dir = Path(args.output_dir).expanduser() if args.output_dir else (default_out_dir / project_name)
    else:
        parent_doi = raw_arg
        project_name = doi_to_project_name(parent_doi)
        project_dir = Path(args.output_dir).expanduser() if args.output_dir else Path(project_name)
    output_path = project_dir / "refs_raw.json"

    if output_path.exists() and not args.yes:
        if args.json or not sys.stdin.isatty():
            msg = f"ERROR: {output_path} exists; pass --yes to force overwrite."
            if args.json:
                print(json.dumps({"ok": False, "error": msg}))
            else:
                print(msg, file=sys.stderr)
            raise SystemExit(2)
        answer = input(f"{output_path} already exists. Overwrite? [y/N] ").strip().lower()
        if answer != "y":
            raise SystemExit(0)

    project_dir.mkdir(parents=True, exist_ok=True)
    result = extract_references(parent_doi, user_agent, pdf_path=pdf_path, cfg=cfg)
    atomic_write_text(output_path, json.dumps(result, ensure_ascii=False, indent=2) + "\n")

    if args.json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "project_dir": str(project_dir),
                    "raw_path": str(output_path),
                    "total": result.get("total", 0),
                    "with_doi": result.get("with_doi", 0),
                    "without_doi": result.get("without_doi", 0),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(f"Saved {result.get('total', 0)} references to {output_path}")


if __name__ == "__main__":
    main()
