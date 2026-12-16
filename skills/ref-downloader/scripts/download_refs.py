#!/usr/bin/env python3
"""Thin wrapper delegating PDF/SI downloads to ``ref_downloader.pipeline.runner``."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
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

from _config import load_config  # noqa: E402
from ref_downloader.config import is_fail_fast_env  # noqa: E402
from ref_downloader.models import RunConfig  # noqa: E402
from ref_downloader.pipeline.runner import (  # noqa: E402
    RunController,
    _report_row_has_actionable_unresolved as report_row_has_actionable_unresolved,
    _report_row_has_scheduled_auto_retry as report_row_has_scheduled_auto_retry,
    _report_row_has_unresolved as report_row_has_unresolved,
)
from ref_downloader.publishers.registry import publisher_strategy  # noqa: E402
from ref_downloader.state import (  # noqa: E402
    STATUS_ALREADY_EXISTS,
    STATUS_DOWNLOADED,
    STATUS_FAILED,
    STATUS_IGNORED,
    STATUS_MANUAL,
    STATUS_MANUAL_RESOLVED,
    STATUS_NOT_FOUND,
)


def _resolve_validated_target(target: str) -> tuple[Path, Path]:
    p = Path(target).expanduser()
    if p.suffix == ".json" and p.exists():
        return p.parent, p
    if p.is_dir() and (p / "refs_validated.json").exists():
        return p, p / "refs_validated.json"
    nested = p.parent / f"{p.name}_refs" / p.name
    if (nested / "refs_validated.json").exists():
        return nested, nested / "refs_validated.json"
    raise FileNotFoundError(f"Cannot find refs_validated.json in '{target}'")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Download PDFs and SI using OA fast lane + Playwright.")
    parser.add_argument("target", help="Project directory or path to refs_validated.json")
    parser.add_argument("--config", default="", help="Path to alternate TOML config file.")
    parser.add_argument("--auto", action="store_true", help="Non-interactive auto mode with async retry queue.")
    parser.add_argument("--fail-fast", action="store_true", help="Stop on first actionable unresolved ref.")
    parser.add_argument("--yes", action="store_true", help="Accepted for pipeline flag consistency.")
    parser.add_argument("--browser", choices=["auto", "edge", "cloak"], default=None)
    parser.add_argument("--layout", choices=["split-si", "per-paper", "flat"], default=None)
    parser.add_argument("--zotero-dedup", choices=["none", "skip", "si-only", "link", "copy"], default="none")
    parser.add_argument("--oa-only", action="store_true")
    parser.add_argument("--main-only", action="store_true")
    parser.add_argument("--si-only", action="store_true")
    parser.add_argument("--no-si", action="store_true")
    parser.add_argument("--no-oa", action="store_true")
    parser.add_argument("--cdp-url", default=None)
    parser.add_argument("--use-default-edge-profile", action="store_true")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    return parser


def main(argv: Optional[list[str]] = None) -> None:
    args = build_parser().parse_args(argv)
    config_path = Path(args.config) if args.config else None
    cfg = load_config(config_path)

    if args.cdp_url:
        cfg = replace(cfg, browser=replace(cfg.browser, cdp_url=args.cdp_url.strip()))
    if args.use_default_edge_profile:
        cfg = replace(cfg, browser=replace(cfg.browser, use_default_edge_profile=True))
    if args.no_oa:
        cfg = replace(cfg, oa=replace(cfg.oa, enabled=False))

    try:
        project_dir, validated_path = _resolve_validated_target(args.target)
    except FileNotFoundError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)

    val_data = json.loads(validated_path.read_text(encoding="utf-8"))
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
    if args.json:
        print(json.dumps({"ok": True, **result}, ensure_ascii=False, indent=2, default=str))
    else:
        rows = result.get("rows", [])
        ok_cnt = sum(1 for r in rows if any(x in (r.get("pdf_status") or "") for x in ("downloaded", "already_exists")))
        print(f"Download finished: {ok_cnt}/{len(rows)} main PDFs ready in {project_dir}")


__all__ = [
    "RunController",
    "STATUS_ALREADY_EXISTS",
    "STATUS_DOWNLOADED",
    "STATUS_FAILED",
    "STATUS_IGNORED",
    "STATUS_MANUAL",
    "STATUS_MANUAL_RESOLVED",
    "STATUS_NOT_FOUND",
    "main",
    "publisher_strategy",
    "report_row_has_actionable_unresolved",
    "report_row_has_scheduled_auto_retry",
    "report_row_has_unresolved",
]

if __name__ == "__main__":
    main()
