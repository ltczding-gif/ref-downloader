"""Unified ``refdl`` CLI entrypoint with 9 subcommands and ``--json`` support."""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import urllib.request
from dataclasses import replace
from pathlib import Path
from typing import Any, Optional

from ref_downloader import APP_NAME, __version__
from ref_downloader.browser.cloak import is_cloakbrowser_available
from ref_downloader.config import (
    Config,
    is_fail_fast_env,
    load_config,
    resolve_cloak_profile_dir,
    resolve_edge_profile_dir,
    user_agent_from,
    warn_if_placeholder_mailto,
)
from ref_downloader.export.bib_ris import export_bibtex, export_ris
from ref_downloader.export.manifest import export_manifest_json
from ref_downloader.export.report import export_postmortem_md, export_report_md
from ref_downloader.models import RunConfig
from ref_downloader.network import (
    get_bypass_domains,
    make_httpx_client,
    resolve_api_proxy,
)
from ref_downloader.pipeline.extract import extract_references
from ref_downloader.pipeline.inputs import (
    ensure_project_input_compatible,
    load_project_raw,
    resolve_batch_inputs,
    resolve_input as resolve_mode_a_input,
)
from ref_downloader.pipeline.runner import RunController
from ref_downloader.pipeline.validate import (
    resolve_input as resolve_validate_input,
    validate_references,
)
from ref_downloader.state import RunStore, atomic_write_text
from ref_downloader.zotero.rdf_export import export_zotero_rdf


def _parse_only_ids(raw_values: Optional[list[str]]) -> Optional[set[int]]:
    if not raw_values:
        return None
    ids: set[int] = set()
    for val in raw_values:
        for part in str(val).split(","):
            tok = part.strip()
            if not tok:
                continue
            if "-" in tok:
                lo_s, hi_s = tok.split("-", 1)
                if lo_s.strip().isdigit() and hi_s.strip().isdigit():
                    lo, hi = int(lo_s.strip()), int(hi_s.strip())
                    if lo <= hi:
                        ids.update(range(lo, hi + 1))
            elif tok.isdigit():
                ids.add(int(tok))
    return ids or None


def _parse_year_range(raw: Optional[str]) -> Optional[tuple[int, int]]:
    if not raw:
        return None
    text = raw.strip()
    if "-" in text:
        lo_s, hi_s = text.split("-", 1)
        lo = int(lo_s.strip()) if lo_s.strip().isdigit() else 1800
        hi = int(hi_s.strip()) if hi_s.strip().isdigit() else 2100
        return (min(lo, hi), max(lo, hi))
    if text.isdigit():
        yr = int(text)
        return (yr, yr)
    raise ValueError(f"Invalid --year specification: {raw!r} (expected YYYY or YYYY-YYYY)")


def _parse_publishers(raw_values: Optional[list[str]]) -> Optional[set[str]]:
    if not raw_values:
        return None
    pubs = {
        part.strip().lower()
        for val in raw_values
        for part in str(val).split(",")
        if part.strip()
    }
    return pubs or None


def _apply_cli_config_overrides(cfg: Config, args: argparse.Namespace) -> Config:
    browser_cfg = cfg.browser
    oa_cfg = cfg.oa
    out_cfg = cfg.output

    cdp_url = getattr(args, "cdp_url", None)
    if cdp_url:
        browser_cfg = replace(browser_cfg, cdp_url=str(cdp_url).strip())
    if getattr(args, "use_default_edge_profile", False):
        browser_cfg = replace(browser_cfg, use_default_edge_profile=True)
    browser_flag = getattr(args, "browser", None)
    if browser_flag:
        browser_cfg = replace(browser_cfg, backend=str(browser_flag).strip().lower())

    if getattr(args, "no_oa", False):
        oa_cfg = replace(oa_cfg, enabled=False)
    if getattr(args, "no_si", False) or getattr(args, "main_only", False):
        out_cfg = replace(out_cfg, download_si=False)
    layout = getattr(args, "layout", None)
    if layout:
        out_cfg = replace(out_cfg, default_layout=str(layout))

    return replace(cfg, browser=browser_cfg, oa=oa_cfg, output=out_cfg)


def _build_run_config(cfg: Config, args: argparse.Namespace) -> RunConfig:
    layout = getattr(args, "layout", None) or cfg.output.default_layout
    download_si = cfg.output.download_si and not getattr(args, "no_si", False) and not getattr(args, "main_only", False)
    backend = getattr(args, "browser", None) or cfg.browser.backend
    return RunConfig(
        layout=layout,  # type: ignore[arg-type]
        auto_mode=bool(getattr(args, "auto", False)),
        fail_fast=bool(getattr(args, "fail_fast", False)) or is_fail_fast_env(),
        dry_run=bool(getattr(args, "dry_run", False)),
        oa_only=bool(getattr(args, "oa_only", False)),
        main_only=bool(getattr(args, "main_only", False)),
        si_only=bool(getattr(args, "si_only", False)),
        only_ids=_parse_only_ids(getattr(args, "only", None)),
        year_range=_parse_year_range(getattr(args, "year", None)),
        publishers=_parse_publishers(getattr(args, "publisher", None)),
        zotero_dedup=getattr(args, "zotero_dedup", "none") or "none",  # type: ignore[arg-type]
        browser_backend=backend,  # type: ignore[arg-type]
        download_si=download_si,
    )


def _run_async(coro: Any) -> Any:
    if sys.platform == "win32":
        try:
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        except Exception:
            pass
    return asyncio.run(coro)


def _emit_output(payload: dict[str, Any], *, as_json: bool, text_lines: list[str]) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    else:
        for line in text_lines:
            print(line)


def _load_json_file(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _resolve_validated_project(target: str) -> tuple[Path, Path]:
    p = Path(target).expanduser()
    if p.is_file() and p.suffix.lower() == ".json":
        return p.parent, p
    if p.is_dir():
        cand = p / "refs_validated.json"
        if cand.is_file():
            return p, cand
    nested = p.parent / f"{p.name}_refs" / p.name
    if (nested / "refs_validated.json").is_file():
        return nested, nested / "refs_validated.json"
    raise FileNotFoundError(f"Cannot find refs_validated.json in '{target}'")


def _resolve_project_dir(target: str) -> Path:
    p = Path(target).expanduser()
    if p.is_file() and p.suffix.lower() == ".json":
        return p.parent
    if p.is_dir():
        return p
    nested = p.parent / f"{p.name}_refs" / p.name
    if nested.is_dir():
        return nested
    raise FileNotFoundError(f"Project directory does not exist: '{target}'")


def _check_tcp_port(host: str, port: int, timeout_s: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def _read_windows_wininet_proxy() -> dict[str, Any]:
    if sys.platform != "win32":
        return {"supported": False}
    try:
        import winreg

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as k:
            enable, _ = winreg.QueryValueEx(k, "ProxyEnable")
            try:
                server, _ = winreg.QueryValueEx(k, "ProxyServer")
            except OSError:
                server = ""
            try:
                override, _ = winreg.QueryValueEx(k, "ProxyOverride")
            except OSError:
                override = ""
        return {
            "supported": True,
            "proxy_enable": bool(enable),
            "proxy_server": str(server or ""),
            "proxy_override": str(override or ""),
        }
    except Exception as exc:
        return {"supported": True, "error": str(exc)}


def _detect_mihomo_tun_adapter() -> dict[str, Any]:
    if sys.platform != "win32":
        return {"present": False, "details": ""}
    try:
        proc = subprocess.run(
            ["ipconfig"],
            capture_output=True,
            text=True,
            timeout=2.5,
            encoding="utf-8",
            errors="replace",
        )
        text = proc.stdout or ""
        matched_lines = [
            ln.strip()
            for ln in text.splitlines()
            if any(tok in ln.lower() for tok in ("mihomo", "meta", "clash"))
        ]
        return {"present": bool(matched_lines), "details": "; ".join(matched_lines[:3])}
    except Exception:
        return {"present": False, "details": ""}


def _find_edge_binary() -> Optional[str]:
    if sys.platform == "win32":
        candidates = [
            Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
            / "Microsoft"
            / "Edge"
            / "Application"
            / "msedge.exe",
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
            / "Microsoft"
            / "Edge"
            / "Application"
            / "msedge.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        ]
        for c in candidates:
            if c.is_file():
                return str(c)
    elif sys.platform == "darwin":
        mac_candidates = [
            Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            Path.home() / "Applications" / "Microsoft Edge.app" / "Contents" / "MacOS" / "Microsoft Edge",
        ]
        for c in mac_candidates:
            if c.is_file():
                return str(c)
    for name in ("msedge", "microsoft-edge", "microsoft-edge-stable"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _find_webview2_runtime() -> dict[str, Any]:
    if sys.platform != "win32":
        return {"available": False, "detail": "Windows WebView2 check only"}
    try:
        import winreg

        guid = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
        for hive, sub in (
            (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{guid}"),
            (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{guid}"),
            (winreg.HKEY_CURRENT_USER, rf"Software\Microsoft\EdgeUpdate\Clients\{guid}"),
        ):
            try:
                with winreg.OpenKey(hive, sub) as k:
                    pv, _ = winreg.QueryValueEx(k, "pv")
                    if pv:
                        return {"available": True, "version": str(pv)}
            except OSError:
                continue
    except Exception:
        pass
    # Fallback directory probe
    for base in (
        os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
        os.environ.get("PROGRAMFILES", r"C:\Program Files"),
    ):
        wv_dir = Path(base) / "Microsoft" / "EdgeWebView" / "Application"
        if wv_dir.is_dir():
            return {"available": True, "path": str(wv_dir)}
    return {"available": False, "version": ""}


def _check_profile_lock(profile_dir: Path) -> dict[str, Any]:
    exists = profile_dir.exists()
    lock_files = ("SingletonLock", "lockfile", "SingletonSocket")
    locked = any((profile_dir / name).exists() for name in lock_files) if exists else False
    return {
        "path": str(profile_dir),
        "exists": exists,
        "locked": locked,
    }


def _probe_api_endpoint(name: str, url: str, cfg: Config) -> dict[str, Any]:
    ua = user_agent_from(cfg)
    try:
        with make_httpx_client(url, cfg, timeout=3.0, headers={"User-Agent": ua}) as client:
            resp = client.get(url)
            return {
                "name": name,
                "url": url,
                "reachable": resp.status_code < 500,
                "status_code": resp.status_code,
            }
    except Exception as exc:
        return {
            "name": name,
            "url": url,
            "reachable": False,
            "error": f"{type(exc).__name__}: {str(exc)[:100]}",
        }


def run_doctor_checks(cfg: Optional[Config] = None, *, check_apis: bool = True) -> dict[str, Any]:
    """Run non-destructive environment, browser, GUI, proxy, API, and Zotero checks."""
    eff_cfg = cfg or load_config()

    # 1. Python
    py_info = {
        "version": sys.version.split()[0],
        "executable": sys.executable,
        "ok": sys.version_info >= (3, 11),
    }

    # 2. Playwright + Edge
    pw_spec = importlib.util.find_spec("playwright")
    pw_ver = ""
    if pw_spec is not None:
        try:
            pw_ver = importlib.metadata.version("playwright")
        except Exception:
            pw_ver = "installed"
    edge_bin = _find_edge_binary()
    isolated_profile = resolve_edge_profile_dir(eff_cfg)
    edge_info = {
        "binary": edge_bin or "",
        "binary_found": bool(edge_bin),
        "isolated_profile": _check_profile_lock(isolated_profile),
        "use_default_edge_profile": eff_cfg.browser.use_default_edge_profile,
        "cdp_url": eff_cfg.browser.cdp_url,
    }

    # 3. CloakBrowser
    cloak_avail = is_cloakbrowser_available()
    cloak_info = {
        "available": cloak_avail,
        "profile_dir": str(resolve_cloak_profile_dir(eff_cfg)),
        "requested_backend": eff_cfg.browser.backend,
    }

    # 4. GUI / WebView2
    webview_avail = importlib.util.find_spec("webview") is not None
    pythonnet_avail = importlib.util.find_spec("pythonnet") is not None
    fastapi_avail = importlib.util.find_spec("fastapi") is not None
    uvicorn_avail = importlib.util.find_spec("uvicorn") is not None
    wv2 = _find_webview2_runtime()
    gui_info = {
        "pywebview": webview_avail,
        "pythonnet": pythonnet_avail,
        "fastapi": fastapi_avail,
        "uvicorn": uvicorn_avail,
        "webview2_runtime": wv2,
        "ready": bool(webview_avail and fastapi_avail and uvicorn_avail and (wv2.get("available") or sys.platform != "win32")),
    }

    # 5. Clash / Proxy / Bypass
    api_proxy_url, api_proxy_warn = resolve_api_proxy(eff_cfg)
    bypass_domains = get_bypass_domains(eff_cfg)
    clash_port_open = _check_tcp_port("127.0.0.1", 7897, timeout_s=0.35)
    wininet = _read_windows_wininet_proxy()
    tun_info = _detect_mihomo_tun_adapter()
    env_proxies = {
        k: os.environ.get(k, "")
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
        if os.environ.get(k)
    }
    network_info = {
        "bypass_clash_for_publishers": eff_cfg.network.bypass_clash_for_publishers,
        "bypass_domain_count": len(bypass_domains),
        "api_proxy_setting": eff_cfg.network.api_proxy,
        "resolved_api_proxy": api_proxy_url or "direct",
        "api_proxy_warning": api_proxy_warn or "",
        "clash_port_7897_open": clash_port_open,
        "wininet": wininet,
        "mihomo_tun_adapter": tun_info,
        "env_proxies": env_proxies,
    }

    # 6. API reachability
    api_checks: list[dict[str, Any]] = []
    if check_apis:
        api_checks = [
            _probe_api_endpoint("crossref", "https://api.crossref.org/works?rows=1", eff_cfg),
            _probe_api_endpoint("openalex", "https://api.openalex.org/works?per-page=1", eff_cfg),
            _probe_api_endpoint(
                "unpaywall",
                f"https://api.unpaywall.org/v2/10.1038/nature12373?email={eff_cfg.crossref.mailto}",
                eff_cfg,
            ),
        ]

    # 7. Zotero DB readability
    zdb_raw = (eff_cfg.zotero.db_path or "").strip()
    zotero_info: dict[str, Any] = {
        "configured": bool(zdb_raw),
        "db_path": zdb_raw,
        "exists": False,
        "readable": False,
    }
    if zdb_raw:
        zdb_path = Path(zdb_raw).expanduser()
        zotero_info["exists"] = zdb_path.is_file()
        if zdb_path.is_file():
            try:
                from ref_downloader.zotero.dedup import _readonly_zotero_conn

                with _readonly_zotero_conn(zdb_path) as conn:
                    cnt = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
                zotero_info["readable"] = True
                zotero_info["item_count"] = int(cnt)
            except Exception as exc:
                zotero_info["error"] = str(exc)[:120]
            try:
                from ref_downloader.zotero.dedup import resolve_zotero_base_dir

                configured_base = (getattr(eff_cfg.zotero, "base_attachment_path", "") or "").strip()
                base_dir = resolve_zotero_base_dir(configured_base, zdb_path)
                zotero_info["base_attachment_path"] = str(base_dir) if base_dir else ""
                zotero_info["base_attachment_source"] = (
                    "config" if configured_base else ("prefs.js" if base_dir else "none")
                )
            except Exception as exc:
                zotero_info["base_attachment_error"] = str(exc)[:120]

    return {
        "app": APP_NAME,
        "version": __version__,
        "config_sources": eff_cfg.source_files,
        "crossref_mailto": eff_cfg.crossref.mailto,
        "python": py_info,
        "playwright": {"installed": pw_spec is not None, "version": pw_ver},
        "edge": edge_info,
        "cloakbrowser": cloak_info,
        "gui": gui_info,
        "network": network_info,
        "apis": api_checks,
        "zotero": zotero_info,
    }


def _resolve_raw_data(
    resolved: dict[str, Any],
    args: argparse.Namespace,
    cfg: Config,
    existing_raw: Optional[dict[str, Any]],
    *,
    refresh: bool,
) -> dict[str, Any]:
    if resolved["mode"] == "b":
        incoming_raw = resolved["refs_raw"]
    else:
        parent_doi = resolved["parent_doi"]
        if existing_raw is not None:
            ensure_project_input_compatible(
                existing_raw, {**existing_raw, "parent_doi": parent_doi, "sources": []}
            )
            if parent_doi and not refresh:
                return existing_raw
        pdf_arg = Path(args.pdf_path).expanduser() if args.pdf_path else resolved.get("pdf_path")
        incoming_raw = extract_references(
            parent_doi,
            user_agent_from(cfg),
            cfg=cfg,
            pdf_path=pdf_arg,
            resolve_unstructured=not args.no_resolve_unstructured,
        )

    if existing_raw is not None:
        ensure_project_input_compatible(existing_raw, incoming_raw)
        if not refresh and len(existing_raw["references"]) == len(incoming_raw["references"]):
            return existing_raw
    return incoming_raw


def _handle_extract(args: argparse.Namespace, cfg: Config) -> int:
    if not args.input and not args.zotero_collection and not args.pdf_dir:
        msg = "error: provide <input>, --zotero-collection, or --pdf-dir"
        if args.json:
            print(json.dumps({"ok": False, "error": msg}))
        else:
            print(msg, file=sys.stderr)
        return 2

    if not args.json:
        warn_if_placeholder_mailto(cfg)

    resolved = resolve_batch_inputs(
        args.input,
        zotero_collection=args.zotero_collection or "",
        pdf_dir=Path(args.pdf_dir) if args.pdf_dir else None,
        mode=args.mode,
        single=args.single,
        cfg=cfg,
    )

    project_name = resolved["project_name"]
    if args.output_dir:
        out_root = Path(args.output_dir).expanduser().resolve()
        project_dir = out_root / project_name
    elif resolved["mode"] == "a" and args.input and not resolved.get("pdf_path"):
        out_root = Path.cwd() / f"{project_name}_refs"
        project_dir = out_root / project_name
    elif resolved.get("pdf_path") is not None:
        pdf_p = Path(resolved["pdf_path"])
        out_root = pdf_p.parent / f"{pdf_p.stem}_refs"
        project_dir = out_root / project_name
    else:
        out_root = Path.cwd() / f"{project_name}_refs"
        project_dir = out_root / project_name

    project_dir.mkdir(parents=True, exist_ok=True)
    raw_path = project_dir / "refs_raw.json"

    existing_raw = load_project_raw(raw_path)
    if existing_raw is not None and resolved["mode"] == "b":
        ensure_project_input_compatible(existing_raw, resolved["refs_raw"])
    if existing_raw is not None and not args.yes:
        if args.json or not sys.stdin.isatty():
            err = f"{raw_path} already exists; pass --yes to refresh compatible references."
            if args.json:
                print(json.dumps({"ok": False, "error": err}))
            else:
                print(f"ERROR: {err}", file=sys.stderr)
            return 2
        ans = input(f"{raw_path} already exists. Refresh references? [y/N] ").strip().lower()
        if ans != "y":
            return 0

    raw_payload = _resolve_raw_data(resolved, args, cfg, existing_raw, refresh=True)
    atomic_write_text(raw_path, json.dumps(raw_payload, ensure_ascii=False, indent=2) + "\n")
    summary = {
        "ok": True,
        "mode": resolved["mode"],
        "project_dir": str(project_dir),
        "raw_path": str(raw_path),
        "total": raw_payload.get("total", len(raw_payload.get("references", []))),
        "with_doi": raw_payload.get("with_doi", 0),
        "without_doi": raw_payload.get("without_doi", 0),
    }
    _emit_output(
        summary,
        as_json=args.json,
        text_lines=[
            f"Extracted {summary['total']} references ({summary['with_doi']} with DOI, {summary['without_doi']} without DOI)",
            f"Saved: {raw_path}",
        ],
    )
    return 0


def _handle_validate(args: argparse.Namespace, cfg: Config) -> int:
    if not args.json:
        warn_if_placeholder_mailto(cfg)
    project_dir, raw_path, validated_path = resolve_validate_input(args.target)
    raw_data = _load_json_file(raw_path)
    existing = _load_json_file(validated_path) if validated_path.is_file() else None

    validated = validate_references(
        raw_data,
        cfg=cfg,
        existing_validated=existing,
        enrich_oa=(not args.no_oa) and cfg.oa.enabled,
    )
    atomic_write_text(validated_path, json.dumps(validated, ensure_ascii=False, indent=2) + "\n")
    summary = {
        "ok": True,
        "project_dir": str(project_dir),
        "validated_path": str(validated_path),
        "summary": validated.get("summary", {}),
    }
    s = summary["summary"]
    _emit_output(
        summary,
        as_json=args.json,
        text_lines=[
            f"Validated: total={s.get('total', 0)} verified={s.get('verified', 0)} failed={s.get('failed', 0)} no_doi={s.get('no_doi', 0)}",
            f"Saved: {validated_path}",
        ],
    )
    return 0


def _handle_download(args: argparse.Namespace, cfg: Config) -> int:
    eff_cfg = _apply_cli_config_overrides(cfg, args)
    run_cfg = _build_run_config(eff_cfg, args)
    project_dir, validated_path = _resolve_validated_project(args.target)
    val_data = _load_json_file(validated_path)
    refs = val_data.get("references", []) or []

    controller = RunController(project_dir, refs, cfg=eff_cfg, run_config=run_cfg)
    result = _run_async(controller.run())
    rows = result.get("rows", []) if isinstance(result, dict) else []
    payload = {
        "ok": True,
        **result,
    }
    ok_cnt = sum(1 for r in rows if any(x in (r.get("pdf_status") or "") for x in ("downloaded", "already_exists")))
    _emit_output(
        payload,
        as_json=args.json,
        text_lines=[
            f"Run finished: {result.get('run_id', '')} | refs={len(rows)} | main_ok={ok_cnt}",
            f"Project dir: {project_dir}",
        ],
    )
    return 0


def _handle_run(args: argparse.Namespace, cfg: Config) -> int:
    if not args.input and not args.zotero_collection and not args.pdf_dir:
        msg = "error: provide <input>, --zotero-collection, or --pdf-dir"
        if args.json:
            print(json.dumps({"ok": False, "error": msg}))
        else:
            print(msg, file=sys.stderr)
        return 2

    eff_cfg = _apply_cli_config_overrides(cfg, args)
    run_cfg = _build_run_config(eff_cfg, args)
    if not args.json:
        warn_if_placeholder_mailto(eff_cfg)

    resolved = resolve_batch_inputs(
        args.input,
        zotero_collection=args.zotero_collection or "",
        pdf_dir=Path(args.pdf_dir) if args.pdf_dir else None,
        mode=args.mode,
        single=args.single,
        cfg=eff_cfg,
    )
    project_name = resolved["project_name"]
    if args.output_dir:
        out_root = Path(args.output_dir).expanduser().resolve()
        project_dir = out_root / project_name
    elif resolved.get("pdf_path") is not None:
        pdf_p = Path(resolved["pdf_path"])
        out_root = pdf_p.parent / f"{pdf_p.stem}_refs"
        project_dir = out_root / project_name
    else:
        out_root = Path.cwd() / f"{project_name}_refs"
        project_dir = out_root / project_name

    project_dir.mkdir(parents=True, exist_ok=True)
    raw_path = project_dir / "refs_raw.json"
    validated_path = project_dir / "refs_validated.json"

    existing_raw = load_project_raw(raw_path)
    raw_data = _resolve_raw_data(resolved, args, eff_cfg, existing_raw, refresh=args.yes)
    if raw_data is not existing_raw:
        atomic_write_text(raw_path, json.dumps(raw_data, ensure_ascii=False, indent=2) + "\n")

    existing_val = _load_json_file(validated_path) if validated_path.is_file() else None
    val_data = validate_references(
        raw_data,
        cfg=eff_cfg,
        existing_validated=existing_val,
        enrich_oa=(not args.no_oa) and eff_cfg.oa.enabled,
    )
    atomic_write_text(validated_path, json.dumps(val_data, ensure_ascii=False, indent=2) + "\n")

    refs = val_data.get("references", []) or []
    controller = RunController(project_dir, refs, cfg=eff_cfg, run_config=run_cfg)
    result = _run_async(controller.run())
    rows = result.get("rows", []) if isinstance(result, dict) else []
    ok_cnt = sum(1 for r in rows if any(x in (r.get("pdf_status") or "") for x in ("downloaded", "already_exists")))
    payload = {
        "ok": True,
        "mode": resolved["mode"],
        "project_dir": str(project_dir),
        "raw_path": str(raw_path),
        "validated_path": str(validated_path),
        **result,
    }
    _emit_output(
        payload,
        as_json=args.json,
        text_lines=[
            f"Run finished ({resolved['mode'].upper()}): {result.get('run_id', '')} | total={result.get('total_refs', len(refs))} | main_ok={ok_cnt}",
            f"Project dir: {project_dir}",
        ],
    )
    return 0


def _handle_retry(args: argparse.Namespace, cfg: Config) -> int:
    eff_cfg = _apply_cli_config_overrides(cfg, args)
    project_dir, validated_path = _resolve_validated_project(args.project_dir)
    val_data = _load_json_file(validated_path)
    all_refs = val_data.get("references", []) or []

    store = RunStore(project_dir)
    try:
        rows_by_id = {int(r["ref_id"]): r for r in store.get_all_ref_results()}
    finally:
        store.close()

    selected_ids: set[int] = set()
    for ref in all_refs:
        rid = int(ref["id"])
        row = rows_by_id.get(rid)
        if not row:
            selected_ids.add(rid)
            continue
        pdf_st = str(row.get("pdf_status") or "").lower()
        si_st = str(row.get("si_status") or "").lower()
        if args.si_only:
            if not any(x in si_st for x in ("downloaded", "already_exists", "non_pdf_asset_saved", "not_applicable", "ignored")):
                selected_ids.add(rid)
        elif args.failed_only:
            if "failed" in pdf_st or "manual_pending" in pdf_st or "failed" in si_st or "manual_pending" in si_st:
                selected_ids.add(rid)
        else:
            if not any(x in pdf_st for x in ("downloaded", "already_exists", "ignored")):
                selected_ids.add(rid)
            elif not any(x in si_st for x in ("downloaded", "already_exists", "non_pdf_asset_saved", "not_applicable", "ignored")):
                selected_ids.add(rid)

    run_cfg = RunConfig(
        layout=args.layout or eff_cfg.output.default_layout,  # type: ignore[arg-type]
        auto_mode=bool(args.auto),
        fail_fast=bool(args.fail_fast) or is_fail_fast_env(),
        si_only=bool(args.si_only),
        only_ids=selected_ids if selected_ids else set(),
        browser_backend=args.browser or eff_cfg.browser.backend,  # type: ignore[arg-type]
        download_si=eff_cfg.output.download_si,
    )

    if not selected_ids:
        payload = {"ok": True, "project_dir": str(project_dir), "retried_count": 0, "rows": []}
        _emit_output(payload, as_json=args.json, text_lines=["No unresolved references require retry."])
        return 0

    controller = RunController(project_dir, all_refs, cfg=eff_cfg, run_config=run_cfg)
    result = _run_async(controller.run())
    payload = {"ok": True, "retried_count": len(selected_ids), **result}
    _emit_output(
        payload,
        as_json=args.json,
        text_lines=[f"Retry finished: {len(selected_ids)} ref(s) targeted in {project_dir}"],
    )
    return 0


def _handle_status(args: argparse.Namespace, cfg: Config) -> int:
    project_dir = _resolve_project_dir(args.project_dir)
    store = RunStore(project_dir)
    try:
        rows = store.sync_report_with_existing_files(layout=cfg.output.default_layout)
    finally:
        store.close()

    total = len(rows)
    if total == 0 and (project_dir / "refs_validated.json").is_file():
        val = _load_json_file(project_dir / "refs_validated.json")
        total = len(val.get("references", []) or [])

    main_ok = sum(1 for r in rows if any(x in str(r.get("pdf_status") or "") for x in ("downloaded", "already_exists", "manual_resolved")))
    si_ok = sum(1 for r in rows if any(x in str(r.get("si_status") or "") for x in ("downloaded", "already_exists", "non_pdf_asset_saved")))
    manual = sum(1 for r in rows if "manual_pending" in str(r.get("pdf_status") or ""))
    failed = sum(1 for r in rows if "failed" in str(r.get("pdf_status") or ""))

    payload = {
        "ok": True,
        "project_dir": str(project_dir),
        "total": total,
        "main_ok": main_ok,
        "si_ok": si_ok,
        "manual_pending": manual,
        "failed": failed,
        "rows": rows,
    }
    _emit_output(
        payload,
        as_json=args.json,
        text_lines=[
            f"Project: {project_dir}",
            f"Total: {total} | Main OK: {main_ok} | SI OK: {si_ok} | Manual: {manual} | Failed: {failed}",
        ],
    )
    return 0


def _handle_export(args: argparse.Namespace, cfg: Config) -> int:
    project_dir = _resolve_project_dir(args.project_dir)
    val_path = project_dir / "refs_validated.json"
    raw_path = project_dir / "refs_raw.json"
    parent_doi = ""
    parent_title = ""
    refs: list[dict[str, Any]] = []
    if val_path.is_file():
        val = _load_json_file(val_path)
        refs = val.get("references", []) or []
        parent_doi = str(val.get("parent_doi") or "")
        parent_title = str(val.get("parent_title") or "")
    elif raw_path.is_file():
        raw = _load_json_file(raw_path)
        refs = raw.get("references", []) or []
        parent_doi = str(raw.get("parent_doi") or "")
        parent_title = str(raw.get("parent_title") or "")

    store = RunStore(project_dir)
    try:
        rows = store.sync_report_with_existing_files(layout=cfg.output.default_layout)
        if not refs and rows:
            refs = rows
    finally:
        store.close()

    formats_raw = (args.format or "zotero-rdf,bib,ris,md,json").lower()
    if formats_raw == "all":
        formats = ["zotero-rdf", "bib", "ris", "md", "json"]
    else:
        formats = [f.strip() for f in formats_raw.split(",") if f.strip()]

    written: dict[str, str] = {}
    for fmt in formats:
        if fmt in ("zotero-rdf", "zotero", "rdf"):
            p = export_zotero_rdf(refs, rows, project_dir)
            written["zotero-rdf"] = str(p)
        elif fmt == "bib":
            p = export_bibtex(refs, rows, project_dir)
            written["bib"] = str(p)
        elif fmt == "ris":
            p = export_ris(refs, rows, project_dir)
            written["ris"] = str(p)
        elif fmt in ("md", "report"):
            p = export_report_md(refs, rows, project_dir, parent_doi=parent_doi, parent_title=parent_title)
            written["md"] = str(p)
        elif fmt == "json":
            p = export_manifest_json(
                refs,
                rows,
                project_dir,
                parent_doi=parent_doi,
                parent_title=parent_title,
                layout=cfg.output.default_layout,
            )
            written["json"] = str(p)
        elif fmt == "postmortem":
            p = export_postmortem_md(project_dir, report_rows=rows)
            written["postmortem"] = str(p)

    payload = {"ok": True, "project_dir": str(project_dir), "exported": written}
    _emit_output(
        payload,
        as_json=args.json,
        text_lines=[f"Exported ({k}): {v}" for k, v in written.items()],
    )
    return 0


def _handle_doctor(args: argparse.Namespace, cfg: Config) -> int:
    diag = run_doctor_checks(cfg, check_apis=not getattr(args, "offline", False))
    gui_line = f"  GUI:          ready={diag['gui']['ready']} (pywebview={diag['gui']['pywebview']})"
    if sys.platform == "win32":
        gui_line = (
            f"  GUI:          ready={diag['gui']['ready']} "
            f"(pywebview={diag['gui']['pywebview']} webview2={diag['gui']['webview2_runtime'].get('available')})"
        )
    net = diag["network"]
    bypass_line = (
        f"  Proxy bypass: enabled={net['bypass_clash_for_publishers']} "
        f"({net['bypass_domain_count']} publisher domains)"
    )
    clash_extras: list[str] = []
    if net.get("clash_port_7897_open"):
        clash_extras.append("clash_port_7897=open")
    if net.get("mihomo_tun_adapter", {}).get("present"):
        clash_extras.append("mihomo_tun=present")
    if clash_extras:
        bypass_line += f" [{', '.join(clash_extras)}]"

    lines = [
        f"ref-downloader {diag['version']} doctor",
        f"  Python:       {diag['python']['version']} ({diag['python']['executable']})",
        f"  Playwright:   {diag['playwright']['installed']} ({diag['playwright']['version']})",
        f"  Edge binary:  {diag['edge']['binary'] or 'not found (Playwright Chromium fallback)'}",
        f"  Edge profile: {diag['edge']['isolated_profile']['path']} (locked={diag['edge']['isolated_profile']['locked']})",
        f"  CloakBrowser: {'available' if diag['cloakbrowser']['available'] else 'not installed (optional)'}",
        gui_line,
        bypass_line,
        f"  API proxy:    {net['resolved_api_proxy']}",
        f"  Zotero DB:    configured={diag['zotero']['configured']} readable={diag['zotero']['readable']}",
    ]
    for api in diag.get("apis", []):
        status = api.get("status_code") if api.get("reachable") else api.get("error", "unreachable")
        lines.append(f"  API {api['name']}: {status}")
    _emit_output(diag, as_json=args.json, text_lines=lines)
    return 0


def _handle_gui(args: argparse.Namespace, cfg: Config) -> int:
    required_pkgs = ("fastapi", "uvicorn") if args.headless_server else ("webview", "fastapi", "uvicorn")
    missing = [pkg for pkg in required_pkgs if importlib.util.find_spec(pkg) is None]
    if missing:
        hint = (
            'Install with: pip install -e ".[gui]" (or `pip install fastapi uvicorn` for --headless-server).'
            if args.headless_server
            else 'Install with: pip install -e ".[gui]" (or pass --headless-server if fastapi/uvicorn are installed).'
        )
        msg = f"GUI dependencies missing ({', '.join(missing)}). {hint}"
        if args.json:
            print(json.dumps({"ok": False, "error": msg}))
        else:
            print(f"ERROR: {msg}", file=sys.stderr)
        return 2

    from ref_downloader.gui.desktop import launch_gui

    config_path = Path(args.config) if getattr(args, "config", None) else None
    launch_gui(
        host=args.host,
        port=args.port,
        headless_server=bool(args.headless_server),
        config_path=config_path,
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="Path to alternate TOML config file (overrides config.local.toml).",
    )
    shared.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON output.",
    )

    parser = argparse.ArgumentParser(
        prog="refdl",
        description="ref-downloader: academic reference extractor, validator, OA fetcher, and browser-assisted PDF/SI downloader.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--config", default=None, help="Path to alternate TOML config file.")
    parser.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")

    sub = parser.add_subparsers(dest="command", metavar="<subcommand>")

    # 1. run
    p_run = sub.add_parser("run", parents=[shared], help="Run full Mode A/B pipeline (extract -> validate -> download).")
    p_run.add_argument("input", nargs="?", default=None, help="DOI, PDF path, .bib/.ris/.txt/.csv, or query.")
    p_run.add_argument("--zotero-collection", default="", help="Read batch from a Zotero collection name.")
    p_run.add_argument("--pdf-dir", default=None, help="Scan a directory of PDFs as Mode B batch.")
    p_run.add_argument("--pdf-path", default=None, help="Optional parent PDF path for local ref fallback.")
    p_run.add_argument("--output-dir", default="", help="Override output root directory.")
    p_run.add_argument("--mode", choices=["auto", "a", "b"], default="auto", help="Force Mode A or Mode B.")
    p_run.add_argument("--single", action="store_true", help="Treat single DOI/PDF as Mode B single paper.")
    p_run.add_argument("--layout", choices=["split-si", "per-paper", "flat"], default=None)
    p_run.add_argument("--zotero-dedup", choices=["none", "skip", "si-only", "link", "copy"], default="none")
    p_run.add_argument("--oa-only", action="store_true", help="Only run zero-browser OA fast lane.")
    p_run.add_argument("--main-only", action="store_true", help="Download main PDFs only (skip SI).")
    p_run.add_argument("--si-only", action="store_true", help="Download SI only for existing main PDFs.")
    p_run.add_argument("--only", action="append", default=None, help="Filter ref IDs (e.g. 1,3,5-8).")
    p_run.add_argument("--year", default=None, help="Filter publication year or range (e.g. 2020-2024).")
    p_run.add_argument("--publisher", action="append", default=None, help="Filter publisher key(s).")
    p_run.add_argument("--browser", choices=["auto", "edge", "cloak"], default=None)
    p_run.add_argument("--dry-run", action="store_true", help="Preview resolved plan without downloading.")
    p_run.add_argument("--yes", action="store_true", help="Refresh compatible existing references.")
    p_run.add_argument("--auto", action="store_true", help="Non-interactive auto mode with async retry queue.")
    p_run.add_argument("--fail-fast", action="store_true", help="Stop on first actionable unresolved ref.")
    p_run.add_argument("--no-si", action="store_true", help="Disable SI download.")
    p_run.add_argument("--no-oa", action="store_true", help="Disable OA enrichment/fast lane.")
    p_run.add_argument("--no-resolve-unstructured", action="store_true", help="Skip bibliographic API lookup for non-DOI citations.")
    p_run.add_argument("--cdp-url", default=None, help="Attach to an existing Edge CDP endpoint.")
    p_run.add_argument("--use-default-edge-profile", action="store_true", help="Use OS default Edge profile.")

    # 2. extract
    p_ext = sub.add_parser("extract", parents=[shared], help="Extract references (Mode A) or resolve Mode B inputs into refs_raw.json.")
    p_ext.add_argument("input", nargs="?", default=None, help="DOI, PDF path, .bib/.ris/.txt/.csv, or query.")
    p_ext.add_argument("--zotero-collection", default="", help="Read batch from a Zotero collection name.")
    p_ext.add_argument("--pdf-dir", default=None, help="Scan a directory of PDFs.")
    p_ext.add_argument("--pdf-path", default=None, help="Optional parent PDF path for fitz/GROBID fallback.")
    p_ext.add_argument("--output-dir", default="", help="Override output root directory.")
    p_ext.add_argument("--mode", choices=["auto", "a", "b"], default="auto")
    p_ext.add_argument("--single", action="store_true")
    p_ext.add_argument("--yes", action="store_true", help="Refresh compatible references without prompting.")
    p_ext.add_argument("--no-resolve-unstructured", action="store_true", help="Skip bibliographic API lookup for non-DOI citations.")

    # 3. validate
    p_val = sub.add_parser("validate", parents=[shared], help="Validate and enrich refs_raw.json into refs_validated.json.")
    p_val.add_argument("target", help="Project directory or path to refs_raw.json.")
    p_val.add_argument("--no-oa", action="store_true", help="Skip OA metadata enrichment.")

    # 4. download
    p_dl = sub.add_parser("download", parents=[shared], help="Download main PDFs and SI from refs_validated.json.")
    p_dl.add_argument("target", help="Project directory or path to refs_validated.json.")
    p_dl.add_argument("--layout", choices=["split-si", "per-paper", "flat"], default=None)
    p_dl.add_argument("--zotero-dedup", choices=["none", "skip", "si-only", "link", "copy"], default="none")
    p_dl.add_argument("--oa-only", action="store_true")
    p_dl.add_argument("--main-only", action="store_true")
    p_dl.add_argument("--si-only", action="store_true")
    p_dl.add_argument("--only", action="append", default=None)
    p_dl.add_argument("--year", default=None)
    p_dl.add_argument("--publisher", action="append", default=None)
    p_dl.add_argument("--browser", choices=["auto", "edge", "cloak"], default=None)
    p_dl.add_argument("--dry-run", action="store_true")
    p_dl.add_argument("--auto", action="store_true")
    p_dl.add_argument("--fail-fast", action="store_true")
    p_dl.add_argument("--no-si", action="store_true")
    p_dl.add_argument("--no-oa", action="store_true")
    p_dl.add_argument("--cdp-url", default=None)
    p_dl.add_argument("--use-default-edge-profile", action="store_true")

    # 5. retry
    p_ret = sub.add_parser("retry", parents=[shared], help="Retry unresolved references in an existing project.")
    p_ret.add_argument("project_dir", help="Project directory containing refs_validated.json.")
    p_ret.add_argument("--browser", choices=["auto", "edge", "cloak"], default=None)
    p_ret.add_argument("--failed-only", action="store_true")
    p_ret.add_argument("--si-only", action="store_true")
    p_ret.add_argument("--auto", action="store_true")
    p_ret.add_argument("--fail-fast", action="store_true")
    p_ret.add_argument("--layout", choices=["split-si", "per-paper", "flat"], default=None)

    # 6. status
    p_st = sub.add_parser("status", parents=[shared], help="Inspect project download status.")
    p_st.add_argument("project_dir", help="Project directory.")

    # 7. export
    p_exp = sub.add_parser("export", parents=[shared], help="Export project manifests (zotero-rdf, bib, ris, md, json).")
    p_exp.add_argument("project_dir", help="Project directory.")
    p_exp.add_argument(
        "--format",
        default="zotero-rdf,bib,ris,md,json",
        help="Comma-separated formats: zotero-rdf,bib,ris,md,json (or 'all').",
    )

    # 8. doctor
    p_doc = sub.add_parser("doctor", parents=[shared], help="Run environment, browser, proxy/Clash, API, and Zotero checks.")
    p_doc.add_argument("--offline", action="store_true", help="Skip live API reachability probes.")

    # 9. gui
    p_gui = sub.add_parser("gui", parents=[shared], help="Launch lightweight pywebview + FastAPI GUI.")
    p_gui.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1).")
    p_gui.add_argument("--port", type=int, default=0, help="Bind port (default 0 = ephemeral).")
    p_gui.add_argument("--headless-server", action="store_true", help="Run FastAPI/uvicorn without pywebview window.")

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 0

    config_path = Path(args.config) if getattr(args, "config", None) else None
    cfg = load_config(config_path)

    try:
        if args.command == "run":
            return _handle_run(args, cfg)
        if args.command == "extract":
            return _handle_extract(args, cfg)
        if args.command == "validate":
            return _handle_validate(args, cfg)
        if args.command == "download":
            return _handle_download(args, cfg)
        if args.command == "retry":
            return _handle_retry(args, cfg)
        if args.command == "status":
            return _handle_status(args, cfg)
        if args.command == "export":
            return _handle_export(args, cfg)
        if args.command == "doctor":
            return _handle_doctor(args, cfg)
        if args.command == "gui":
            return _handle_gui(args, cfg)
    except FileNotFoundError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except ValueError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
