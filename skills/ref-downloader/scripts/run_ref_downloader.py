#!/usr/bin/env python3
"""Single-entry thin wrapper delegating full pipeline runs to ``ref_downloader``."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import replace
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
from ref_downloader.config import is_fail_fast_env  # noqa: E402
from ref_downloader.models import (  # noqa: E402
    RunConfig,
    doi_to_project_name,
    looks_like_doi,
)
from ref_downloader.pipeline.extract import extract_references  # noqa: E402
from ref_downloader.pipeline.inputs import (  # noqa: E402
    resolve_batch_inputs,
    resolve_doi_from_pdf_text,
    resolve_doi_from_zotero,
    resolve_input,
)
from ref_downloader.pipeline.runner import RunController  # noqa: E402
from ref_downloader.pipeline.validate import validate_references  # noqa: E402
from ref_downloader.state import atomic_write_text  # noqa: E402

SCRIPTS_DIR = _SCRIPTS_DIR
LEGACY_ROOT_FILENAMES = (
    "fetch_refs.py",
    "fetch_refs_playwright.py",
    "fetch_refs_v2.py",
)
SEVEN_DAYS_SECONDS = 7 * 24 * 60 * 60


def cleanup_output_dir_root(output_dir: Path) -> None:
    for name in LEGACY_ROOT_FILENAMES:
        target = output_dir / name
        if target.exists() and target.is_file():
            target.unlink()

    now = time.time()
    for path in output_dir.glob("*.log"):
        try:
            if path.is_file() and (now - path.stat().st_mtime) > SEVEN_DAYS_SECONDS:
                path.unlink()
        except Exception:
            continue


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the full ref-downloader pipeline from a DOI, PDF path, or Mode B input.",
    )
    parser.add_argument("input", help="DOI string, local PDF path, .bib/.ris/.txt/.csv, or query")
    parser.add_argument("--output-dir", default="", help="Override OUTPUT_DIR.")
    parser.add_argument("--config", default="", help="Path to alternate TOML config file.")
    parser.add_argument("--mode", choices=["auto", "a", "b"], default="auto")
    parser.add_argument("--single", action="store_true")
    parser.add_argument("--layout", choices=["split-si", "per-paper", "flat"], default=None)
    parser.add_argument("--zotero-dedup", choices=["none", "skip", "si-only", "link", "copy"], default="none")
    parser.add_argument("--browser", choices=["auto", "edge", "cloak"], default=None)
    parser.add_argument("--oa-only", action="store_true")
    parser.add_argument("--main-only", action="store_true")
    parser.add_argument("--si-only", action="store_true")
    parser.add_argument("--no-si", action="store_true")
    parser.add_argument("--no-oa", action="store_true")
    parser.add_argument("--yes", action="store_true", help="Non-interactive: overwrite refs_raw.json.")
    parser.add_argument("--auto", action="store_true", help="Non-interactive auto mode with async retry queue.")
    parser.add_argument("--fail-fast", action="store_true", help="Stop after first actionable unresolved ref.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> None:
    args = parse_args(argv)
    config_path = Path(args.config) if args.config else None
    cfg = load_config(config_path)
    if args.no_oa:
        cfg = replace(cfg, oa=replace(cfg.oa, enabled=False))

    if not args.json:
        warn_if_placeholder_mailto(cfg)

    resolved = resolve_batch_inputs(
        args.input,
        mode=args.mode,
        single=args.single,
        cfg=cfg,
    )
    project_name = resolved["project_name"]
    if args.output_dir:
        output_dir = Path(args.output_dir).expanduser().resolve()
    elif resolved.get("pdf_path") is not None:
        pdf_p = Path(resolved["pdf_path"])
        output_dir = pdf_p.parent / f"{pdf_p.stem}_refs"
    else:
        output_dir = Path.cwd() / f"{project_name}_refs"

    output_dir.mkdir(parents=True, exist_ok=True)
    project_dir = output_dir / project_name
    project_dir.mkdir(parents=True, exist_ok=True)

    raw_path = project_dir / "refs_raw.json"
    validated_path = project_dir / "refs_validated.json"

    if raw_path.exists() and not args.yes:
        raw_data = json.loads(raw_path.read_text(encoding="utf-8"))
    else:
        if resolved["mode"] == "b":
            raw_data = resolved["refs_raw"]
        else:
            raw_data = extract_references(
                resolved["parent_doi"],
                user_agent_from(cfg),
                cfg=cfg,
                pdf_path=resolved.get("pdf_path"),
            )
        atomic_write_text(raw_path, json.dumps(raw_data, ensure_ascii=False, indent=2) + "\n")

    existing_val = json.loads(validated_path.read_text(encoding="utf-8")) if validated_path.exists() else None
    val_data = validate_references(
        raw_data,
        cfg=cfg,
        existing_validated=existing_val,
        enrich_oa=(not args.no_oa) and cfg.oa.enabled,
    )
    atomic_write_text(validated_path, json.dumps(val_data, ensure_ascii=False, indent=2) + "\n")

    refs = val_data.get("references", []) or []
    layout = args.layout or cfg.output.default_layout
    download_si = cfg.output.download_si and not args.no_si and not args.main_only
    backend = args.browser or cfg.browser.backend

    run_cfg = RunConfig(
        layout=layout,  # type: ignore[arg-type]
        auto_mode=bool(args.auto),
        fail_fast=bool(args.fail_fast) or is_fail_fast_env(),
        oa_only=bool(args.oa_only),
        main_only=bool(args.main_only),
        si_only=bool(args.si_only),
        zotero_dedup=args.zotero_dedup,  # type: ignore[arg-type]
        browser_backend=backend,  # type: ignore[arg-type]
        download_si=download_si,
    )

    if sys.platform == "win32":
        try:
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        except Exception:
            pass

    controller = RunController(project_dir, refs, cfg=cfg, run_config=run_cfg)
    result = asyncio.run(controller.run())
    cleanup_output_dir_root(output_dir)

    if args.json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "mode": resolved["mode"],
                    "output_dir": str(output_dir),
                    "project_dir": str(project_dir),
                    **result,
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            )
        )
    else:
        print("\n[OK] Wrapper finished.")
        print(f"  Project dir : {project_dir}")
        print(f"  Run artifacts: {project_dir / 'runs'}")


__all__ = [
    "cleanup_output_dir_root",
    "doi_to_project_name",
    "extract_references",
    "looks_like_doi",
    "main",
    "parse_args",
    "resolve_doi_from_pdf_text",
    "resolve_doi_from_zotero",
    "resolve_input",
]

if __name__ == "__main__":
    main()
