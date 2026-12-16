"""Obsidian/RAG-friendly JSON manifest exporter (``manifest.json``)."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Optional, Union

from ref_downloader.state import (
    atomic_write_text,
    find_existing_main_pdf,
    find_existing_si_assets,
)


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


def _rel_str(path: Path, project_dir: Path) -> str:
    try:
        return path.resolve().relative_to(project_dir.resolve()).as_posix()
    except Exception:
        return path.as_posix()


def _parse_si_list(row: dict[str, Any]) -> list[str]:
    raw = row.get("si_paths") if "si_paths" in row else row.get("si_paths_json")
    if isinstance(raw, list):
        return [str(x) for x in raw if x]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(x) for x in parsed if x]
        except json.JSONDecodeError:
            return [s.strip() for s in raw.split(";") if s.strip()]
    return []


def export_manifest_json(
    refs: list[dict[str, Any]],
    store_rows: Union[list[dict[str, Any]], dict[int, dict[str, Any]], None],
    project_dir: Path,
    output_path: Optional[Path] = None,
    *,
    parent_doi: str = "",
    parent_title: str = "",
    layout: str = "split-si",
) -> Path:
    """Write ``manifest.json`` sorted by ``ref_id`` for Obsidian / RAG pipelines."""
    proj_dir = Path(project_dir)
    dest = Path(output_path) if output_path is not None else (proj_dir / "manifest.json")
    row_map = _normalize_store_rows(store_rows)
    sorted_refs = sorted(refs, key=lambda r: int(r["id"]))
    max_id = max((int(r["id"]) for r in sorted_refs), default=99)

    entries: list[dict[str, Any]] = []
    main_ok = 0
    si_ok = 0

    for ref in sorted_refs:
        ref_id = int(ref["id"])
        row = row_map.get(ref_id, {})
        stored_main = str(row.get("main_path") or "")
        stored_si = _parse_si_list(row)

        existing_main = find_existing_main_pdf(
            ref,
            proj_dir,
            layout=layout,
            max_id=max_id,
            stored_main_path=stored_main,
        )
        main_rel = _rel_str(existing_main, proj_dir) if existing_main else stored_main

        existing_si = find_existing_si_assets(
            ref,
            proj_dir,
            layout=layout,
            max_id=max_id,
            stored_si_paths=stored_si,
        )
        si_rels = [_rel_str(p, proj_dir) for p in existing_si] if existing_si else stored_si

        pdf_status = str(row.get("pdf_status") or ("downloaded" if existing_main else "pending"))
        si_status = str(row.get("si_status") or ("downloaded" if existing_si else ""))

        if existing_main or any(x in pdf_status for x in ("downloaded", "already_exists", "manual_resolved")):
            main_ok += 1
        if existing_si or any(x in si_status for x in ("downloaded", "already_exists", "non_pdf_asset_saved")):
            si_ok += 1

        doi = str(ref.get("doi") or "").strip() or None
        entries.append(
            {
                "id": ref_id,
                "label": str(ref.get("label") or row.get("label") or ""),
                "doi": doi,
                "doi_url": f"https://doi.org/{doi}" if doi else None,
                "title": str(ref.get("title") or ""),
                "authors": str(ref.get("authors") or ""),
                "authors_list": list(ref.get("authors_list") or []),
                "year": int(ref.get("year") or 0),
                "journal": str(ref.get("journal") or ""),
                "publisher": str(ref.get("publisher") or row.get("publisher") or "unknown"),
                "volume": str(ref.get("volume") or ""),
                "issue": str(ref.get("issue") or ""),
                "pages": str(ref.get("pages") or ""),
                "oa_source": str(row.get("oa_source") or ref.get("oa_source") or ""),
                "oa_version": str(ref.get("oa_version") or ""),
                "backend_used": str(row.get("backend_used") or ""),
                "pdf_status": pdf_status,
                "si_status": si_status,
                "main_path": main_rel,
                "si_paths": si_rels,
            }
        )

    payload = {
        "schema_version": "1.0",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "parent_doi": parent_doi,
        "parent_title": parent_title,
        "layout": layout,
        "summary": {
            "total": len(entries),
            "main_downloaded": main_ok,
            "si_downloaded": si_ok,
        },
        "references": entries,
    }
    return atomic_write_text(dest, json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


__all__ = ["export_manifest_json"]
