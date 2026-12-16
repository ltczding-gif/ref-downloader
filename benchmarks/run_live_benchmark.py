"""Reproducible paper-by-paper live benchmark and Clash bypass verification for ref-downloader.

Runs one paper at a time sequentially inside an isolated temporary directory (<LOCAL_TEMP>),
capturing each paper's exact EventBus trace (OA fast lane -> browser adapter -> barriers -> SI),
classifying outcomes into:
  - OA_SUCCESS
  - BROWSER_SUCCESS
  - HUMAN_VERIFICATION_REQUIRED
  - SSO_LOGIN_REQUIRED
  - GENUINE_DEFECT

Cleans up all temporary PDFs and browser profiles on exit.
Never modifies live Clash/Mihomo configurations or reads repository tests/.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import shutil
import socket
import sys
import tempfile
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import fitz
import httpx

from ref_downloader import APP_NAME, __version__
from ref_downloader.browser.cloak import is_cloakbrowser_available
from ref_downloader.cli import run_doctor_checks
from ref_downloader.config import Config, load_config, user_agent_from
from ref_downloader.export.bib_ris import export_bibtex, export_ris
from ref_downloader.export.manifest import export_manifest_json
from ref_downloader.models import RunConfig
from ref_downloader.network import (
    build_chromium_proxy_bypass_list,
    build_no_proxy_env,
    get_bypass_domains,
    should_bypass_proxy,
)
from ref_downloader.pipeline.extract import extract_references
from ref_downloader.pipeline.oa_fast_lane import (
    looks_like_valid_pdf_file,
    verify_pdf_matches_ref,
)
from ref_downloader.pipeline.runner import RunController
from ref_downloader.pipeline.validate import (
    _fetch_crossref_raw,
    _fetch_csl_raw,
    _fetch_datacite_raw,
    _fetch_openalex_raw,
    fetch_metadata,
    validate_references,
)
from ref_downloader.queues.manual import AutoInteractionChannel
from ref_downloader.zotero.rdf_export import export_zotero_rdf

# Curated 18-DOI multi-publisher benchmark set spanning OA Fast Lane, Gold OA Multi-SI,
# Preprints, and Campus/Subscription publishers.
BENCHMARK_DOIS: list[dict[str, str]] = [
    {"doi": "10.48550/arXiv.1706.03762", "group": "OA/Preprint", "expected_pub": "arxiv", "note": "arXiv classic preprint"},
    {"doi": "10.1371/journal.pone.0123456", "group": "OA/Gold", "expected_pub": "plos", "note": "PLOS ONE Gold OA"},
    {"doi": "10.3390/catal11020254", "group": "OA/Gold", "expected_pub": "mdpi", "note": "MDPI Catalysts Gold OA"},
    {"doi": "10.3389/fchem.2020.00441", "group": "OA/Gold", "expected_pub": "frontiers", "note": "Frontiers in Chemistry Gold OA"},
    {"doi": "10.1038/s41467-020-18964-x", "group": "OA/Multi-SI", "expected_pub": "nature", "note": "Nature Communications Gold OA + Multi-SI"},
    {"doi": "10.1038/s41467-021-24455-4", "group": "OA/Multi-SI", "expected_pub": "nature", "note": "Nature Communications Gold OA + Multi-SI"},
    {"doi": "10.3762/bjoc.16.178", "group": "OA/Gold", "expected_pub": "beilstein", "note": "Beilstein J. Org. Chem. Diamond OA"},
    {"doi": "10.1101/2020.03.11.987958", "group": "OA/Preprint", "expected_pub": "biorxiv", "note": "bioRxiv preprint"},
    {"doi": "10.26434/chemrxiv.15000484/v1", "group": "OA/Preprint", "expected_pub": "chemrxiv", "note": "ChemRxiv preprint"},
    {"doi": "10.1093/nsr/nwaa215", "group": "Campus/OA-Hybrid", "expected_pub": "oup", "note": "OUP National Science Review (anti-hijack + OA)"},
    {"doi": "10.1021/jacs.0c09100", "group": "Campus/Subscription", "expected_pub": "acs", "note": "ACS JACS (Silverchair)"},
    {"doi": "10.1016/j.joule.2020.05.015", "group": "Campus/Subscription", "expected_pub": "elsevier", "note": "Elsevier Joule (ScienceDirect)"},
    {"doi": "10.1002/anie.201916578", "group": "Campus/Subscription", "expected_pub": "wiley", "note": "Wiley Angew. Chem. (Atypon)"},
    {"doi": "10.1039/d5qo01181g", "group": "Campus/Subscription", "expected_pub": "rsc", "note": "RSC Org. Chem. Front."},
    {"doi": "10.1007/s10586-023-04231-3", "group": "Campus/Subscription", "expected_pub": "springer", "note": "Springer Cluster Computing"},
    {"doi": "10.1088/1361-6528/ab8d6c", "group": "Campus/Subscription", "expected_pub": "iop", "note": "IOP Nanotechnology (IOPscience)"},
    {"doi": "10.1109/5.726791", "group": "Campus/Subscription", "expected_pub": "ieee", "note": "IEEE Proceedings (IEEE Xplore)"},
    {"doi": "10.1103/PhysRevLett.116.061102", "group": "Campus/Subscription", "expected_pub": "aps", "note": "APS Physical Review Letters"},
]

REGISTRY_PROBES: list[tuple[str, str]] = [
    ("Crossref", "10.1021/jacs.0c09100"),
    ("OpenAlex", "10.48550/arXiv.1706.03762"),
    ("DataCite", "10.5281/zenodo.25224775"),
    ("doi.org CSL-JSON", "10.1360/sspma-2022-0260"),
]

ENDPOINT_PROBES: list[tuple[str, str, str]] = [
    ("ACS", "publisher", "https://pubs.acs.org/doi/10.1021/jacs.0c09100"),
    ("RSC", "publisher", "https://pubs.rsc.org/en/content/articlelanding/2025/qo/d5qo01181g"),
    ("Elsevier", "publisher", "https://www.sciencedirect.com/"),
    ("Wiley", "publisher", "https://onlinelibrary.wiley.com/doi/10.1002/anie.201916578"),
    ("Nature/Springer", "publisher", "https://www.nature.com/articles/s41467-020-18964-x"),
    ("SpringerLink", "publisher", "https://link.springer.com/article/10.1007/s10586-023-04231-3"),
    ("IOPscience", "publisher", "https://iopscience.iop.org/article/10.1088/1361-6528/ab8d6c"),
    ("IEEE Xplore", "publisher", "https://ieeexplore.ieee.org/document/726791"),
    ("OUP Academic", "publisher", "https://academic.oup.com/nsr/article/doi/10.1093/nsr/nwaa215/5899990"),
    ("APS Journals", "publisher", "https://journals.aps.org/prl/abstract/10.1103/PhysRevLett.116.061102"),
    ("Crossref API", "metadata_api", "https://api.crossref.org/works?rows=1"),
    ("OpenAlex API", "metadata_api", "https://api.openalex.org/works?per-page=1"),
]

HUMAN_VERIFICATION_TOKENS: tuple[str, ...] = (
    "cloudflare",
    "radware",
    "elsevier_pdf_security_verification",
    "elsevier_crasolve_shell",
    "captcha",
    "challenge_title",
    "request_rejected",
    "perimeterx",
    "verify_human",
    "human_verification",
)

SSO_LOGIN_TOKENS: tuple[str, ...] = (
    "institution_auth_redirect",
    "institutional_login_required",
    "auth_redirect",
    "login_required",
    "shibboleth",
    "paywall",
    "subscription_required",
)


def _sanitize_text(text: str) -> str:
    """Strip any accidental local user directory paths before writing report text."""
    out = text or ""
    home = str(Path.home())
    if home:
        out = out.replace(home, "<USER_HOME>")
        out = out.replace(home.lower(), "<USER_HOME>")
    user_name = Path.home().name
    if user_name and len(user_name) >= 2:
        out = re.sub(rf"([A-Za-z]:\\Users\\){re.escape(user_name)}", r"\1<USER>", out, flags=re.IGNORECASE)
        out = re.sub(rf"(/home/|/Users/){re.escape(user_name)}", r"\1<USER>", out, flags=re.IGNORECASE)
    return out


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _check_port_open(host: str, port: int, timeout_s: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def _probe_http(url: str, proxy_url: Optional[str], ua: str, timeout_s: float = 12.0) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        with httpx.Client(
            trust_env=False,
            proxy=proxy_url,
            timeout=timeout_s,
            follow_redirects=True,
            headers={
                "User-Agent": ua,
                "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            },
        ) as client:
            resp = client.get(url)
            ms = (time.perf_counter() - t0) * 1000.0
            final_host = resp.url.host or ""
            return {
                "ok": resp.status_code < 400,
                "status": str(resp.status_code),
                "ms": round(ms, 1),
                "final_host": final_host,
                "note": "ok" if resp.status_code < 400 else f"http_{resp.status_code}",
            }
    except Exception as exc:
        ms = (time.perf_counter() - t0) * 1000.0
        return {
            "ok": False,
            "status": "ERR",
            "ms": round(ms, 1),
            "final_host": "",
            "note": type(exc).__name__,
        }


def run_stage_environment(cfg: Config, *, proxy_url: Optional[str] = None) -> dict[str, Any]:
    doc = run_doctor_checks(cfg, check_apis=False)
    bypass_domains = get_bypass_domains(cfg)
    chrome_bypass = build_chromium_proxy_bypass_list(cfg)
    no_proxy_env = build_no_proxy_env(cfg)
    return {
        "app": f"{APP_NAME} {__version__}",
        "python": doc["python"]["version"],
        "playwright": doc["playwright"]["version"],
        "edge_found": doc["edge"]["binary_found"],
        "cloakbrowser_available": is_cloakbrowser_available(),
        "gui_ready": doc["gui"]["ready"],
        "proxy_url_configured": bool(proxy_url),
        "bypass_clash_enabled": cfg.network.bypass_clash_for_publishers,
        "bypass_domain_count": len(bypass_domains),
        "chromium_bypass_entries": len(chrome_bypass.split(";")) if chrome_bypass else 0,
        "no_proxy_entries": len(no_proxy_env.split(",")) if no_proxy_env else 0,
    }


def run_stage_extract_and_registries(cfg: Config) -> dict[str, Any]:
    ua = user_agent_from(cfg)
    parent_doi = "10.1038/s41467-020-18964-x"
    t0 = time.perf_counter()
    extracted = extract_references(
        parent_doi,
        ua,
        cfg=cfg,
        resolve_unstructured=False,
    )
    extract_s = round(time.perf_counter() - t0, 2)

    registry_rows: list[dict[str, Any]] = []
    for reg_name, doi in REGISTRY_PROBES:
        rt0 = time.perf_counter()
        if reg_name == "Crossref":
            raw = _fetch_crossref_raw(doi, cfg, ua)
            hit = bool(raw)
        elif reg_name == "OpenAlex":
            raw = _fetch_openalex_raw(doi, cfg, ua)
            hit = bool(raw and (raw.get("title") or raw.get("id")))
        elif reg_name == "DataCite":
            raw = _fetch_datacite_raw(doi, cfg, ua)
            hit = bool(raw and raw.get("data"))
        else:
            raw = _fetch_csl_raw(doi, cfg, ua)
            hit = bool(raw and (raw.get("title") or raw.get("DOI") or raw.get("container-title")))
        elapsed_ms = round((time.perf_counter() - rt0) * 1000.0, 1)
        casc = fetch_metadata(doi, ua, cfg=cfg)
        registry_rows.append(
            {
                "registry": reg_name,
                "doi": doi,
                "direct_hit": hit,
                "ms": elapsed_ms,
                "cascade_source": casc.get("source_registry", "-"),
                "title_present": bool(casc.get("title")),
            }
        )

    raw_bench = {
        "parent_doi": "benchmark:multi-publisher",
        "references": [
            {"id": idx, "doi": item["doi"]}
            for idx, item in enumerate(BENCHMARK_DOIS, 1)
        ],
    }
    vt0 = time.perf_counter()
    validated = validate_references(raw_bench, cfg=cfg, enrich_oa=True, rate_limit_delay=0.05)
    validate_s = round(time.perf_counter() - vt0, 2)

    return {
        "extract_parent_doi": parent_doi,
        "extract_elapsed_s": extract_s,
        "extract_sources": extracted.get("sources") or extracted.get("sources_used") or [],
        "extract_total": extracted.get("total", 0),
        "extract_with_doi": extracted.get("with_doi", 0),
        "extract_without_doi": extracted.get("without_doi", 0),
        "registry_rows": registry_rows,
        "validate_elapsed_s": validate_s,
        "validated": validated,
    }


def run_stage_routing_probes(cfg: Config, proxy_url: Optional[str] = None) -> list[dict[str, Any]]:
    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    rows: list[dict[str, Any]] = []
    for name, kind, url in ENDPOINT_PROBES:
        bypass_flag = should_bypass_proxy(url, cfg)
        direct_res = _probe_http(url, None, ua)
        proxy_res = _probe_http(url, proxy_url, ua) if proxy_url else {
            "ok": False,
            "status": "SKIP",
            "ms": 0.0,
            "final_host": "",
            "note": "not_configured",
        }
        rows.append(
            {
                "name": name,
                "kind": kind,
                "url": url,
                "should_bypass": bypass_flag,
                "direct": direct_res,
                "proxy": proxy_res,
            }
        )
    return rows


def _read_events_jsonl(events_path: Path) -> list[dict[str, Any]]:
    if not events_path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in events_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return out


def _classify_main_outcome(
    row: dict[str, Any],
    events: list[dict[str, Any]],
    main_valid: bool,
    meta_match: bool,
    exception_msg: str,
) -> tuple[str, str]:
    """Classify observed paper outcome into one of the 5 canonical categories."""
    if exception_msg:
        return "GENUINE_DEFECT", f"exception: {exception_msg}"

    pdf_status = str(row.get("pdf_status") or "")
    pdf_lower = pdf_status.lower()
    backend = str(row.get("backend_used") or "")
    oa_source = str(row.get("oa_source") or "")

    oa_downloaded = any(
        ev.get("stage") == "oa_fast_lane" and ev.get("action") == "download" and ev.get("result") == "downloaded"
        for ev in events
    )

    if any(tok in pdf_lower for tok in ("downloaded", "already_exists")):
        if not main_valid:
            return "GENUINE_DEFECT", f"saved_file_invalid ({pdf_status})"
        if not meta_match:
            return "GENUINE_DEFECT", f"saved_file_metadata_mismatch ({pdf_status})"
        if backend == "oa_fast_lane" or oa_downloaded:
            return "OA_SUCCESS", f"{oa_source or 'oa_fast_lane'}"
        return "BROWSER_SUCCESS", f"backend={backend or 'edge'}"

    # Gather barrier / diagnostic evidence from row + events
    evidence_blobs = [pdf_lower]
    for ev in events:
        if ev.get("stage") in ("main_pdf", "oa_fast_lane", "barrier", "browser", "circuit_breaker"):
            evidence_blobs.append(
                f"{ev.get('stage', '')}:{ev.get('action', '')}:{ev.get('result', '')}:{ev.get('detail', '')}".lower()
            )
    joined = " | ".join(evidence_blobs)

    if any(tok in joined for tok in HUMAN_VERIFICATION_TOKENS):
        return "HUMAN_VERIFICATION_REQUIRED", pdf_status or "human_verification_barrier"
    if any(tok in joined for tok in SSO_LOGIN_TOKENS):
        return "SSO_LOGIN_REQUIRED", pdf_status or "institutional_login_required"
    if "403" in pdf_lower or "forbidden" in pdf_lower:
        return "HUMAN_VERIFICATION_REQUIRED", f"{pdf_status} (403/anti-bot)"

    return "GENUINE_DEFECT", pdf_status or "unknown_failure"


def _classify_si_outcome(
    row: dict[str, Any],
    events: list[dict[str, Any]],
    si_files: list[Path],
    dup_detected: bool,
) -> str:
    if dup_detected:
        return "SI_GENUINE_DEFECT (duplicate_of_main_pdf)"
    si_status = str(row.get("si_status") or "")
    si_lower = si_status.lower()
    if si_files or any(t in si_lower for t in ("downloaded", "already_exists", "non_pdf_asset_saved")):
        return f"SI_CAPTURED ({len(si_files)} file(s))"
    if "skipped (manual_pending)" in si_lower:
        return "SI_SKIPPED_MAIN_BLOCKED"
    if "not_found" in si_lower or "not_applicable" in si_lower:
        return "SI_NONE_FOUND"
    si_joined = " | ".join(
        f"{ev.get('result', '')}:{ev.get('detail', '')}".lower()
        for ev in events
        if ev.get("stage") == "si"
    )
    if any(tok in si_joined or tok in si_lower for tok in HUMAN_VERIFICATION_TOKENS):
        return f"SI_HUMAN_VERIFICATION ({si_status})"
    if any(tok in si_joined or tok in si_lower for tok in SSO_LOGIN_TOKENS):
        return f"SI_SSO_REQUIRED ({si_status})"
    if "failed" in si_lower:
        return f"SI_GENUINE_DEFECT ({si_status})"
    return si_status or "SI_NOT_ATTEMPTED"


def _summarize_trace(events: list[dict[str, Any]], max_steps: int = 12) -> str:
    """Compact human-readable chronological trace from EventBus events."""
    steps: list[str] = []
    for ev in events:
        st = str(ev.get("stage") or "")
        act = str(ev.get("action") or "")
        res = str(ev.get("result") or "")
        if st in ("run", "browser_session") and act in ("start", "run_finished", "launch"):
            continue
        if st == "ref" and act in ("start", "ref_update"):
            continue
        tok = f"{st}.{act}={res}"
        if not steps or steps[-1] != tok:
            steps.append(tok)
    if len(steps) > max_steps:
        kept = steps[: max_steps - 2] + ["..."] + steps[-2:]
        return " -> ".join(kept)
    return " -> ".join(steps) if steps else "(no events)"


async def observe_single_paper(
    idx: int,
    total: int,
    ref: dict[str, Any],
    meta_info: dict[str, str],
    paper_dir: Path,
    cfg: Config,
) -> dict[str, Any]:
    """Execute RunController for ONE paper sequentially and record its exact trace."""
    doi = str(ref.get("doi") or "")
    pub = str(ref.get("publisher") or "unknown")
    print(f"[bench][{idx:02d}/{total:02d}] Observing {doi} ({pub}) ...", flush=True)

    rc_opts = RunConfig(
        layout="split-si",
        auto_mode=False,
        fail_fast=False,
        browser_backend="auto",
        download_si=True,
    )

    t0 = time.perf_counter()
    exception_msg = ""
    run_res: dict[str, Any] = {}
    run_dir: Optional[Path] = None
    try:
        controller = RunController(
            paper_dir,
            [dict(ref)],
            cfg=cfg,
            run_config=rc_opts,
            interaction_channel=AutoInteractionChannel(),
            jitter_range=(0.0, 0.0),
            sso_probe_enabled=False,
        )
        run_dir = controller.run_dir
        run_res = await controller.run()
    except Exception as exc:
        exception_msg = f"{type(exc).__name__}: {str(exc)[:140]}"

    elapsed_s = round(time.perf_counter() - t0, 2)
    events = _read_events_jsonl(run_dir / "events.jsonl") if run_dir else []
    rows = run_res.get("rows", []) or []
    row = rows[0] if rows else {"id": ref["id"], "doi": doi, "publisher": pub, "pdf_status": "error", "si_status": "error"}

    main_rel = str(row.get("main_path") or "")
    main_abs = (paper_dir / main_rel) if main_rel else None
    if (main_abs is None or not main_abs.is_file()) and (paper_dir / "main").is_dir():
        cands = list((paper_dir / "main").glob("*.pdf"))
        if cands:
            main_abs = cands[0]

    main_valid = False
    meta_match = False
    meta_reason = "-"
    size_kb = 0.0
    pages = 0
    main_sha = ""

    if main_abs and main_abs.is_file():
        size_kb = round(main_abs.stat().st_size / 1024.0, 1)
        main_valid, _ = looks_like_valid_pdf_file(main_abs, stage="main")
        meta_match, meta_reason = verify_pdf_matches_ref(main_abs, ref)
        main_sha = _sha256_file(main_abs)
        try:
            with fitz.open(main_abs) as doc:
                pages = doc.page_count
        except Exception:
            pages = 0

    si_dir = paper_dir / "si"
    si_files = sorted(p for p in si_dir.glob("*") if p.is_file() and not p.name.endswith(".part")) if si_dir.is_dir() else []
    dup_detected = False
    si_details: list[str] = []
    for sf in si_files:
        if main_sha and _sha256_file(sf) == main_sha:
            dup_detected = True
        si_details.append(f"{sf.suffix} ({sf.stat().st_size // 1024} KB)")

    category, root_cause = _classify_main_outcome(row, events, main_valid, meta_match, exception_msg)
    si_outcome = _classify_si_outcome(row, events, si_files, dup_detected)
    trace = _summarize_trace(events)

    print(
        f"    -> {category} | {root_cause} | SI={si_outcome} | {elapsed_s}s\n"
        f"       trace: {trace}",
        flush=True,
    )

    return {
        "id": int(ref["id"]),
        "doi": doi,
        "group": meta_info.get("group", ""),
        "publisher": pub,
        "category": category,
        "root_cause": _sanitize_text(root_cause),
        "elapsed_s": elapsed_s,
        "oa_source": str(row.get("oa_source") or ref.get("oa_source") or "-"),
        "backend_used": str(row.get("backend_used") or "-"),
        "pdf_status": _sanitize_text(str(row.get("pdf_status") or "")),
        "size_kb": size_kb,
        "pages": pages,
        "meta_reason": meta_reason,
        "si_outcome": _sanitize_text(si_outcome),
        "si_count": len(si_files),
        "si_files": si_details,
        "dup_detected": dup_detected,
        "trace": trace,
        "ref": ref,
        "row": row,
    }


def format_markdown_report(
    *,
    env: dict[str, Any],
    ext_val: dict[str, Any],
    routing: list[dict[str, Any]],
    paper_results: list[dict[str, Any]],
    export_sizes: Optional[dict[str, int]],
    mailto: str,
) -> str:
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    validated = ext_val["validated"]
    val_refs = validated.get("references", [])
    val_sum = validated.get("summary", {})

    tally: dict[str, int] = {
        "OA_SUCCESS": 0,
        "BROWSER_SUCCESS": 0,
        "HUMAN_VERIFICATION_REQUIRED": 0,
        "SSO_LOGIN_REQUIRED": 0,
        "GENUINE_DEFECT": 0,
    }
    for pr in paper_results:
        tally[pr["category"]] = tally.get(pr["category"], 0) + 1

    total_papers = len(paper_results)
    total_downloaded = tally["OA_SUCCESS"] + tally["BROWSER_SUCCESS"]
    si_captured_papers = sum(1 for pr in paper_results if pr["si_count"] > 0)
    total_si_files = sum(pr["si_count"] for pr in paper_results)
    duplicate_papers = sum(pr["dup_detected"] for pr in paper_results)

    lines: list[str] = [
        "# `ref-downloader` v0.5.0 Paper-by-Paper Live Multi-Publisher Benchmark Report",
        "",
        f"- **Generated at**: {now_utc}",
        f"- **Application**: `{env['app']}` (Python `{env['python']}`, Playwright `{env['playwright']}`)",
        f"- **Observation Methodology**: **Sequential paper-by-paper execution** (`1` reference per isolated `RunController` run, capturing full `EventBus` / `events.jsonl` trace and exact barrier/root-cause outcome in `<LOCAL_TEMP>`)",
        "",
        "---",
        "",
        "## 1. Environment & Proxy-Bypass Baseline",
        "",
        "| Check | Observed Value |",
        "| :--- | :--- |",
        f"| Browser Available | `{env['edge_found']}` (isolated `<LOCAL_TEMP>` profile) |",
        f"| Optional CloakBrowser Installed | `{env['cloakbrowser_available']}` |",
        f"| GUI Stack Ready (`pywebview` + FastAPI) | `{env['gui_ready']}` |",
        f"| Explicit Proxy Probe Configured | `{env['proxy_url_configured']}` |",
        f"| Publisher Direct-Bypass Enabled | `{env['bypass_clash_enabled']}` ({env['bypass_domain_count']} domains, {env['chromium_bypass_entries']} Chromium bypass entries, {env['no_proxy_entries']} `NO_PROXY` tokens) |",
        "",
        "> **Optional Proxy-Bypass Note**: Application-level `trust_env=False, proxy=None` and Chromium `--proxy-bypass-list` bypass HTTP proxies cleanly for academic publisher domains. If you run a TUN-mode proxy (such as Mihomo/Clash TUN), also apply `docs/clash/ref-downloader-academic-direct.yaml` (see `docs/CLASH_BYPASS.md`).",
        "",
        "---",
        "",
        "## 2. Multi-Source Extraction & Multi-Registry Validation",
        "",
        f"### 2.1 Reference Extraction Cascade (`{ext_val['extract_parent_doi']}`)",
        "",
        f"- **Sources used**: `{', '.join(ext_val['extract_sources']) or 'none'}`",
        f"- **Total extracted**: `{ext_val['extract_total']}` (`{ext_val['extract_with_doi']}` with DOI, `{ext_val['extract_without_doi']}` without DOI)",
        f"- **Elapsed time**: `{ext_val['extract_elapsed_s']}s`",
        "",
        "### 2.2 Multi-Registry Lookup Verification (Crossref, OpenAlex, DataCite, doi.org CSL-JSON)",
        "",
        "| Registry | Probe DOI | Direct API Hit | Latency (ms) | Cascade Source | Title Parsed |",
        "| :--- | :--- | :---: | :---: | :--- | :---: |",
    ]
    for r in ext_val["registry_rows"]:
        lines.append(
            f"| {r['registry']} | `{r['doi']}` | `{r['direct_hit']}` | {r['ms']:.1f} | `{r['cascade_source']}` | `{r['title_present']}` |"
        )

    lines.extend(
        [
            "",
            f"### 2.3 Curated {len(val_refs)}-DOI Validation & OA Enrichment (`{ext_val['validate_elapsed_s']}s`)",
            "",
            f"- **Verified**: `{val_sum.get('verified', 0)}/{val_sum.get('total', 0)}` | **Failed**: `{val_sum.get('failed', 0)}` | **No DOI**: `{val_sum.get('no_doi', 0)}`",
            "",
            "---",
            "",
            "## 3. Direct vs Optional Explicit Proxy Routing Probe",
            "",
            "| Endpoint | Class | `should_bypass_proxy` | Direct Status | Direct (ms) | Proxy Status | Proxy (ms) |",
            "| :--- | :--- | :---: | :---: | :---: | :---: | :---: |",
        ]
    )
    direct_ok = 0
    proxy_ok = 0
    pub_count = 0
    for row in routing:
        d = row["direct"]
        p = row["proxy"]
        if row["kind"] == "publisher":
            pub_count += 1
            if d["ok"]:
                direct_ok += 1
            if p["ok"]:
                proxy_ok += 1
        d_st = f"`{d['status']}` ({d['note']})" if not d["ok"] else f"`{d['status']}`"
        p_st = f"`{p['status']}` ({p['note']})" if not p["ok"] else f"`{p['status']}`"
        lines.append(
            f"| {row['name']} | `{row['kind']}` | `{row['should_bypass']}` | {d_st} | {d['ms']:.1f} | {p_st} | {p['ms']:.1f} |"
        )

    lines.extend(
        [
            "",
            f"- **Publisher HTTP reachability summary**: Direct (`proxy=None`): `{direct_ok}/{pub_count}` HTTP `<400`; Optional Explicit Proxy: `{proxy_ok}/{pub_count}` HTTP `<400`.",
            "",
            "---",
            "",
            "## 4. Paper-by-Paper Sequential Live Observation & Outcome Tally",
            "",
            "### 4.1 Outcome Category Tally",
            "",
            "| Outcome Category | Count | Share | Meaning |",
            "| :--- | :---: | :---: | :--- |",
            f"| `OA_SUCCESS` | {tally['OA_SUCCESS']} | {tally['OA_SUCCESS'] / max(1, total_papers) * 100:.1f}% | Captured via zero-browser OA Fast Lane + PyMuPDF verified |",
            f"| `BROWSER_SUCCESS` | {tally['BROWSER_SUCCESS']} | {tally['BROWSER_SUCCESS'] / max(1, total_papers) * 100:.1f}% | Captured via browser adapter/navigation + PyMuPDF verified |",
            f"| `HUMAN_VERIFICATION_REQUIRED` | {tally['HUMAN_VERIFICATION_REQUIRED']} | {tally['HUMAN_VERIFICATION_REQUIRED'] / max(1, total_papers) * 100:.1f}% | Blocked by human/bot challenge (Cloudflare, Radware, Security Verification, 403) |",
            f"| `SSO_LOGIN_REQUIRED` | {tally['SSO_LOGIN_REQUIRED']} | {tally['SSO_LOGIN_REQUIRED'] / max(1, total_papers) * 100:.1f}% | Institutional subscription paywall / SSO login required |",
            f"| `GENUINE_DEFECT` | {tally['GENUINE_DEFECT']} | {tally['GENUINE_DEFECT'] / max(1, total_papers) * 100:.1f}% | Unexpected code, selector, URL, SI, or verification failure |",
            f"| **Total Observed Papers** | **{total_papers}** | **100.0%** | **Main PDF captured: {total_downloaded}/{total_papers}; SI papers: {si_captured_papers} ({total_si_files} files)** |",
            "",
            "### 4.2 Per-Paper Outcome Summary",
            "",
            "| # | DOI | Publisher | Group | Outcome Category | Root Cause / Route | Size (KB) | Pages | SI Outcome | Time (s) |",
            "| :---: | :--- | :--- | :--- | :--- | :--- | :---: | :---: | :--- | :---: |",
        ]
    )
    for pr in paper_results:
        lines.append(
            f"| {pr['id']} | `{pr['doi']}` | `{pr['publisher']}` | {pr['group']} | `{pr['category']}` | `{pr['root_cause']}` | {pr['size_kb']} | {pr['pages']} | `{pr['si_outcome']}` | {pr['elapsed_s']} |"
        )

    lines.extend(
        [
            "",
            "### 4.3 Per-Paper Execution Traces (Actual Observed Flow)",
            "",
        ]
    )
    for pr in paper_results:
        si_note = f" | SI files: {', '.join(pr['si_files'])} | Main-PDF SHA256 dup: `{pr['dup_detected']}`" if pr["si_count"] else ""
        lines.append(
            f"- **[{pr['id']:02d}] `{pr['doi']}` (`{pr['publisher']}`)** — `{pr['category']}` (`{pr['root_cause']}`){si_note}"
        )
        lines.append(f"  - Trace: `{pr['trace']}`")

    if export_sizes:
        lines.extend(
            [
                "",
                "### 4.4 Research Export Artifacts Verification",
                "",
                f"- `zotero_import.rdf`: `{export_sizes['zotero_rdf_bytes']}` bytes",
                f"- `manifest.bib`: `{export_sizes['bib_bytes']}` bytes",
                f"- `manifest.ris`: `{export_sizes['ris_bytes']}` bytes",
                f"- `manifest.json`: `{export_sizes['manifest_bytes']}` bytes",
            ]
        )

    lines.extend(
        [
            "",
            "---",
            "",
            "## 5. Empirical Conclusions",
            "",
            f"1. **Verified End-to-End Capture**: `{total_downloaded}/{total_papers}` papers downloaded and passed PyMuPDF metadata verification (`{tally['OA_SUCCESS']}` via zero-browser OA Fast Lane, `{tally['BROWSER_SUCCESS']}` via isolated Edge browser).",
            f"2. **Human Verification & SSO Accounting**: `{tally['HUMAN_VERIFICATION_REQUIRED']}` papers explicitly surfaced `HUMAN_VERIFICATION_REQUIRED` (Cloudflare/bot challenge in an unauthenticated isolated Edge profile without `cloakbrowser`), and `{tally['SSO_LOGIN_REQUIRED']}` papers surfaced `SSO_LOGIN_REQUIRED` (subscription paywall).",
            f"3. **Genuine Defect Count**: `{tally['GENUINE_DEFECT']}` genuine code/engine defects observed in the sequential run.",
            f"4. **Multi-SI & SHA256 Dedup**: `{si_captured_papers}` papers captured `{total_si_files}` supplemental files. In `{duplicate_papers}` papers, an SI file matched the main PDF by SHA256.",
            "",
        ]
    )

    report = _sanitize_text("\n".join(lines))
    return report.replace(mailto, "<EMAIL>") if mailto else report


async def async_main(args: argparse.Namespace) -> int:
    if args.config:
        base_cfg = load_config(Path(args.config).expanduser())
    else:
        # Use a clean default Config() so local personal config.local.toml is never leaked into public reports.
        base_cfg = Config()
    cfg = replace(
        base_cfg,
        crossref=replace(base_cfg.crossref, mailto=args.mailto),
    )

    proxy_url = (args.proxy_url or "").strip() or None

    print("[bench] Stage 1/4: Environment & proxy-bypass baseline...", flush=True)
    env = run_stage_environment(cfg, proxy_url=proxy_url)

    print("[bench] Stage 2/4: Multi-source extraction & multi-registry validation...", flush=True)
    ext_val = run_stage_extract_and_registries(cfg)

    print("[bench] Stage 3/4: Direct vs optional proxy routing probes...", flush=True)
    routing = run_stage_routing_probes(cfg, proxy_url=proxy_url)

    val_refs = ext_val["validated"]["references"]

    paper_results: list[dict[str, Any]] = []
    export_sizes: Optional[dict[str, int]] = None

    with tempfile.TemporaryDirectory(prefix="refdl_bench_", ignore_cleanup_errors=True) as tmp_root:
        root_path = Path(tmp_root)
        edge_prof = root_path / "isolated_edge_profile"
        edge_prof.mkdir(parents=True, exist_ok=True)
        run_cfg_obj = replace(
            cfg,
            oa=replace(cfg.oa, enabled=not args.no_oa),
            browser=replace(
                cfg.browser,
                edge_profile_dir=str(edge_prof),
                use_default_edge_profile=False,
                disable_extensions=True,
            ),
        )

        print(f"[bench] Stage 4/4: Sequential paper-by-paper observation ({len(val_refs)} papers)...", flush=True)
        for idx, ref in enumerate(val_refs, 1):
            meta_info = next(
                (b for b in BENCHMARK_DOIS if b["doi"].lower() == str(ref.get("doi") or "").lower()),
                {},
            )
            paper_dir = root_path / f"paper_{idx:02d}"
            paper_dir.mkdir(parents=True, exist_ok=True)
            res = await observe_single_paper(idx, len(val_refs), ref, meta_info, paper_dir, run_cfg_obj)
            paper_results.append(res)

        # Verify Zotero RDF / BibTeX / RIS / manifest export on aggregated paper rows
        export_dir = root_path / "export_check"
        export_dir.mkdir(parents=True, exist_ok=True)
        agg_rows = [pr["row"] for pr in paper_results]
        rdf_path = export_zotero_rdf(val_refs, agg_rows, export_dir)
        bib_path = export_bibtex(val_refs, agg_rows, export_dir)
        ris_path = export_ris(val_refs, agg_rows, export_dir)
        man_path = export_manifest_json(val_refs, agg_rows, export_dir)
        export_sizes = {
            "zotero_rdf_bytes": rdf_path.stat().st_size if rdf_path.is_file() else 0,
            "bib_bytes": bib_path.stat().st_size if bib_path.is_file() else 0,
            "ris_bytes": ris_path.stat().st_size if ris_path.is_file() else 0,
            "manifest_bytes": man_path.stat().st_size if man_path.is_file() else 0,
        }
        shutil.rmtree(root_path, ignore_errors=True)

    report_text = format_markdown_report(
        env=env,
        ext_val=ext_val,
        routing=routing,
        paper_results=paper_results,
        export_sizes=export_sizes,
        mailto=args.mailto,
    )

    out_path = Path(args.out).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(report_text, encoding="utf-8")
    print(f"[bench] Benchmark report written to: {out_path}", flush=True)
    return 0


def main() -> int:
    if sys.platform == "win32":
        try:
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        except Exception:
            pass

    parser = argparse.ArgumentParser(
        description="Run paper-by-paper live multi-publisher benchmark and optional proxy-bypass verification."
    )
    parser.add_argument(
        "--out",
        default=str(Path(__file__).resolve().parent / "results" / "local-bench.md"),
        help="Output Markdown report path.",
    )
    parser.add_argument(
        "--config",
        default="",
        help="Optional explicit TOML config file. Omit to run with clean built-in defaults.",
    )
    parser.add_argument(
        "--proxy-url",
        default="",
        help="Optional explicit HTTP proxy URL (e.g. http://127.0.0.1:7897) for direct-vs-proxy comparison.",
    )
    parser.add_argument(
        "--mailto",
        default="refdl-bench@example.org",
        help="Crossref/Unpaywall polite-pool email (non-personal).",
    )
    parser.add_argument(
        "--no-oa",
        action="store_true",
        help="Disable OA fast lane to observe browser-only publisher adapters.",
    )
    args = parser.parse_args()
    return asyncio.run(async_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
