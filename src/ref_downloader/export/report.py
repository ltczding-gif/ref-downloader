"""Markdown summary report (``report.md``) and postmortem (``postmortem.md``) exporters."""

from __future__ import annotations

import csv
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Optional, Union

from ref_downloader.events import load_events_by_ref
from ref_downloader.state import atomic_write_text


def _normalize_store_rows(
    store_rows: Union[list[dict[str, Any]], dict[int, dict[str, Any]], None],
) -> dict[int, dict[str, Any]]:
    if not store_rows:
        return {}
    if isinstance(store_rows, dict):
        return {int(k): v for k, v in store_rows.items()}
    out: dict[int, dict[str, Any]] = {}
    for row in store_rows:
        rid = row.get("id") if "id" in row else row.get("ref_id")
        if rid is not None:
            out[int(rid)] = row
    return out


def _escape_md_cell(text: str) -> str:
    return (text or "").replace("|", "\\|").replace("\n", " ").strip()


def export_report_md(
    refs: list[dict[str, Any]],
    store_rows: Union[list[dict[str, Any]], dict[int, dict[str, Any]], None],
    project_dir: Path,
    output_path: Optional[Path] = None,
    *,
    parent_doi: str = "",
    parent_title: str = "",
) -> Path:
    """Generate human-readable ``report.md`` with clickable DOI links sorted by ``ref_id``."""
    proj_dir = Path(project_dir)
    dest = Path(output_path) if output_path is not None else (proj_dir / "report.md")
    row_map = _normalize_store_rows(store_rows)
    sorted_refs = sorted(refs, key=lambda r: int(r["id"]))

    main_ok = 0
    si_ok = 0
    manual_cnt = 0
    failed_cnt = 0

    table_rows: list[str] = []
    for ref in sorted_refs:
        ref_id = int(ref["id"])
        row = row_map.get(ref_id, {})
        label = str(ref.get("label") or row.get("label") or f"Ref{ref_id:02d}")
        doi = str(ref.get("doi") or row.get("doi") or "").strip()
        pub = str(ref.get("publisher") or row.get("publisher") or "unknown")
        pdf_st = str(row.get("pdf_status") or "pending")
        si_st = str(row.get("si_status") or "")
        oa_src = str(row.get("oa_source") or ref.get("oa_source") or "")
        main_p = str(row.get("main_path") or "")

        if any(x in pdf_st for x in ("downloaded", "already_exists", "manual_resolved")):
            main_ok += 1
        elif "manual_pending" in pdf_st:
            manual_cnt += 1
        elif "failed" in pdf_st:
            failed_cnt += 1

        if any(x in si_st for x in ("downloaded", "already_exists", "non_pdf_asset_saved")):
            si_ok += 1

        doi_cell = f"[{doi}](https://doi.org/{doi})" if doi else "—"
        title_short = _escape_md_cell(str(ref.get("title") or ""))[:80]
        table_rows.append(
            f"| {ref_id} | {_escape_md_cell(label)} | {doi_cell} | {_escape_md_cell(pub)} "
            f"| {_escape_md_cell(pdf_st)} | {_escape_md_cell(si_st or '—')} "
            f"| {_escape_md_cell(oa_src or '—')} | {_escape_md_cell(main_p or '—')} | {title_short} |"
        )

    lines = [
        "# Reference Download Report",
        "",
        f"- Generated at: {datetime.now().isoformat(timespec='seconds')}",
        f"- Project dir: `{proj_dir}`",
    ]
    if parent_doi:
        lines.append(f"- Parent DOI: [{parent_doi}](https://doi.org/{parent_doi})")
    if parent_title:
        lines.append(f"- Parent Title: {parent_title}")

    lines.extend(
        [
            "",
            "## Summary",
            f"- Total references: {len(sorted_refs)}",
            f"- Main PDF downloaded / existing: {main_ok}",
            f"- SI downloaded / saved: {si_ok}",
            f"- Manual pending: {manual_cnt}",
            f"- Failed: {failed_cnt}",
            "",
            "## References",
            "| ID | Label | DOI | Publisher | PDF Status | SI Status | OA Source | Main Path | Title |",
            "|---:|---|---|---|---|---|---|---|---|",
            *table_rows,
            "",
        ]
    )
    return atomic_write_text(dest, "\n".join(lines), encoding="utf-8")


def _classify_status_bucket(status: str) -> str:
    s = (status or "").lower()
    if "auth_redirect" in s or "sso" in s or "institutional" in s:
        return "auth_redirect"
    if "cloudflare" in s or "radware" in s or "challenge" in s or "captcha" in s:
        return "anti_bot_challenge"
    if "crasolve" in s or "elsevier" in s:
        return "elsevier_viewer"
    if "403" in s or "forbidden" in s:
        return "http_403"
    if "429" in s:
        return "http_429_rate_limit"
    if "timeout" in s:
        return "timeout"
    if "ignored" in s:
        return "ignored"
    if "manual_pending" in s:
        return "manual_pending"
    return "other_failure"


def _load_rows_from_csv(csv_path: Path) -> list[dict[str, Any]]:
    if not csv_path.is_file():
        return []
    with open(csv_path, "r", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def export_postmortem_md(
    project_dir: Path,
    run_dir: Optional[Path] = None,
    *,
    store: Any = None,
    report_rows: Optional[list[dict[str, Any]]] = None,
    events_path: Optional[Path] = None,
    output_path: Optional[Path] = None,
) -> Path:
    """Generate ``postmortem.md`` from ``RunStore`` or ``download_report.csv`` + ``events.jsonl``."""
    proj_dir = Path(project_dir)
    csv_path = proj_dir / "download_report.csv"

    if report_rows is not None:
        rows = list(report_rows)
    elif store is not None:
        rows = store.as_report_rows()
    else:
        rows = _load_rows_from_csv(csv_path)

    rows.sort(key=lambda r: int(r.get("id") if "id" in r else r.get("ref_id") or 0))

    eff_run_dir = Path(run_dir) if run_dir is not None else proj_dir
    dest = Path(output_path) if output_path is not None else (eff_run_dir / "postmortem.md")
    eff_events = events_path if events_path is not None else (eff_run_dir / "events.jsonl")
    events_by_ref = load_events_by_ref(eff_events)

    manual = [r for r in rows if "manual_pending" in str(r.get("pdf_status") or "") or "manual_pending" in str(r.get("si_status") or "")]
    failed = [r for r in rows if "failed" in str(r.get("pdf_status") or "") or "failed" in str(r.get("si_status") or "")]
    ignored = [r for r in rows if "ignored" in str(r.get("pdf_status") or "") or "ignored" in str(r.get("si_status") or "")]

    grouped: dict[str, list[str]] = {}
    seen_grouped_ids: set[int] = set()
    for row in failed + manual + ignored:
        rid = int(row.get("id") if "id" in row else row.get("ref_id") or 0)
        if rid in seen_grouped_ids:
            continue
        seen_grouped_ids.add(rid)
        label = str(row.get("label") or f"Ref{rid:02d}")
        combined_status = f"{row.get('pdf_status', '')} {row.get('si_status', '')}"
        ref_events = events_by_ref.get(rid, [])
        if ref_events:
            last_detail = str(ref_events[-1].get("detail") or ref_events[-1].get("result") or "")
            combined_status = f"{combined_status} {last_detail}"
        bucket = _classify_status_bucket(combined_status)
        grouped.setdefault(bucket, []).append(f"[{rid:02d}] {label}")

    lines = [
        "# Postmortem",
        "",
        f"- Finished at: {datetime.now().isoformat(timespec='seconds')}",
        f"- Project: `{proj_dir}`",
        f"- Root report: `{csv_path}`",
        f"- Run dir: `{eff_run_dir}`",
        "",
        "## Totals",
        f"- Total refs: {len(rows)}",
        f"- Main downloaded/already exists: {sum(1 for r in rows if any(x in str(r.get('pdf_status') or '') for x in ('downloaded', 'exists', 'manual_resolved')))}",
        f"- Main failed: {sum(1 for r in rows if 'failed' in str(r.get('pdf_status') or ''))}",
        f"- Main manual pending: {sum(1 for r in rows if 'manual_pending' in str(r.get('pdf_status') or ''))}",
        f"- Main ignored: {sum(1 for r in rows if 'ignored' in str(r.get('pdf_status') or ''))}",
        f"- SI downloaded/already exists: {sum(1 for r in rows if any(x in str(r.get('si_status') or '') for x in ('downloaded', 'exists', 'non_pdf_asset_saved')))}",
        f"- SI manual pending: {sum(1 for r in rows if 'manual_pending' in str(r.get('si_status') or ''))}",
        f"- SI ignored: {sum(1 for r in rows if 'ignored' in str(r.get('si_status') or ''))}",
        "",
        "## Grouped Issues",
    ]
    if grouped:
        for bucket, refs_list in sorted(grouped.items()):
            lines.append(f"- {bucket}: {', '.join(refs_list)}")
    else:
        lines.append("- none")

    if manual:
        lines.extend(["", "## Manual Pending"])
        for row in manual:
            rid = int(row.get("id") if "id" in row else row.get("ref_id") or 0)
            lines.append(
                f"- [{rid:02d}] {row.get('label', '')}: "
                f"pdf={row.get('pdf_status', '')} | si={row.get('si_status', '')}"
            )

    timed_rows: list[tuple[float, dict[str, Any]]] = []
    for row in rows:
        try:
            dur = float(row.get("ref_duration_s") or 0)
        except (TypeError, ValueError):
            continue
        if dur > 0:
            timed_rows.append((dur, row))
    if timed_rows:
        lines.extend(["", "## Slowest Refs"])
        for dur, row in sorted(timed_rows, key=lambda x: x[0], reverse=True)[:10]:
            rid = int(row.get("id") if "id" in row else row.get("ref_id") or 0)
            lines.append(
                f"- [{rid:02d}] {row.get('label', '')}: {dur:.1f}s"
                f" | pdf={row.get('pdf_status', '')} | si={row.get('si_status', '')}"
            )

    retried = [r for r in rows if int(r.get("retry_count") or 0) > 0]
    if retried:
        lines.extend(["", "## Retry History"])
        for row in retried:
            rid = int(row.get("id") if "id" in row else row.get("ref_id") or 0)
            lines.append(
                f"- [{rid:02d}] {row.get('label', '')}: retries={row.get('retry_count', 0)}"
                f" | pdf_history={row.get('pdf_history', '')}"
                f" | si_history={row.get('si_history', '')}"
            )

    return atomic_write_text(dest, "\n".join(lines) + "\n", encoding="utf-8")


__all__ = [
    "export_postmortem_md",
    "export_report_md",
]
