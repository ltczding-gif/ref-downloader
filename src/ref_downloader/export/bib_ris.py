"""BibTeX (``manifest.bib``) and RIS (``manifest.ris``) exporters sorted by ``ref_id``."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional, Union

from ref_downloader.state import atomic_write_text, find_existing_main_pdf, find_existing_si_assets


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


def _extract_authors(ref: dict[str, Any]) -> list[dict[str, str]]:
    alist = ref.get("authors_list")
    if isinstance(alist, list) and alist:
        out = []
        for a in alist:
            if isinstance(a, dict) and (a.get("family") or a.get("given")):
                out.append(
                    {
                        "family": str(a.get("family") or "").strip(),
                        "given": str(a.get("given") or "").strip(),
                    }
                )
        if out:
            return out

    authors_str = str(ref.get("authors") or "").strip()
    if not authors_str:
        return []
    out = []
    for chunk in authors_str.split(","):
        c = chunk.strip()
        if not c or c.startswith("..."):
            continue
        parts = c.split()
        if len(parts) == 1:
            out.append({"family": parts[0], "given": ""})
        else:
            out.append({"family": parts[0], "given": " ".join(parts[1:])})
    return out


def _escape_bib(text: str) -> str:
    return (text or "").replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")


def _bib_cite_key(ref: dict[str, Any], used_keys: set[str]) -> str:
    ref_id = int(ref["id"])
    raw_label = re.sub(r"[^A-Za-z0-9_]", "", str(ref.get("label") or f"Ref{ref_id:02d}"))
    base = raw_label or f"Ref{ref_id:02d}"
    key = base
    if key in used_keys:
        key = f"{base}_{ref_id}"
    suffix = 2
    while key in used_keys:
        key = f"{base}_{ref_id}_{suffix}"
        suffix += 1
    used_keys.add(key)
    return key


def export_bibtex(
    refs: list[dict[str, Any]],
    store_rows: Union[list[dict[str, Any]], dict[int, dict[str, Any]], None],
    project_dir: Path,
    output_path: Optional[Path] = None,
) -> Path:
    """Export deterministic ``ref_id``-sorted ``manifest.bib`` using full author lists."""
    proj_dir = Path(project_dir)
    dest = Path(output_path) if output_path is not None else (proj_dir / "manifest.bib")
    row_map = _normalize_store_rows(store_rows)
    sorted_refs = sorted(refs, key=lambda r: int(r["id"]))
    max_id = max((int(r["id"]) for r in sorted_refs), default=99)

    used_keys: set[str] = set()
    blocks: list[str] = []

    for ref in sorted_refs:
        ref_id = int(ref["id"])
        cite_key = _bib_cite_key(ref, used_keys)
        authors = _extract_authors(ref)
        author_bib = " and ".join(
            f"{a['family']}, {a['given']}".strip(", ") for a in authors if (a["family"] or a["given"])
        )

        fields: list[tuple[str, str]] = []
        if author_bib:
            fields.append(("author", author_bib))
        if ref.get("title"):
            fields.append(("title", str(ref["title"])))
        if ref.get("journal"):
            fields.append(("journal", str(ref["journal"])))
        if ref.get("year"):
            fields.append(("year", str(ref["year"])))
        if ref.get("volume"):
            fields.append(("volume", str(ref["volume"])))
        if ref.get("issue"):
            fields.append(("number", str(ref["issue"])))
        if ref.get("pages"):
            fields.append(("pages", str(ref["pages"])))
        if ref.get("doi"):
            doi = str(ref["doi"])
            fields.append(("doi", doi))
            fields.append(("url", f"https://doi.org/{doi}"))

        row = row_map.get(ref_id, {})
        main_path = find_existing_main_pdf(
            ref,
            proj_dir,
            max_id=max_id,
            stored_main_path=str(row.get("main_path") or ""),
        )
        if main_path is not None:
            try:
                rel = main_path.resolve().relative_to(proj_dir.resolve()).as_posix()
            except Exception:
                rel = main_path.as_posix()
            fields.append(("file", f":{rel}:application/pdf"))

        lines = [f"@article{{{cite_key},"]
        for k, v in fields:
            lines.append(f"  {k} = {{{_escape_bib(v)}}},")
        lines.append("}")
        blocks.append("\n".join(lines))

    content = "\n\n".join(blocks) + ("\n" if blocks else "")
    return atomic_write_text(dest, content, encoding="utf-8")


def _ris_clean(value: Any) -> str:
    return re.sub(r"[\r\n]+", " ", str(value or "")).strip()


def export_ris(
    refs: list[dict[str, Any]],
    store_rows: Union[list[dict[str, Any]], dict[int, dict[str, Any]], None],
    project_dir: Path,
    output_path: Optional[Path] = None,
) -> Path:
    """Export deterministic ``ref_id``-sorted ``manifest.ris`` using full author lists."""
    proj_dir = Path(project_dir)
    dest = Path(output_path) if output_path is not None else (proj_dir / "manifest.ris")
    row_map = _normalize_store_rows(store_rows)
    sorted_refs = sorted(refs, key=lambda r: int(r["id"]))
    max_id = max((int(r["id"]) for r in sorted_refs), default=99)

    blocks: list[str] = []
    for ref in sorted_refs:
        ref_id = int(ref["id"])
        lines = ["TY  - JOUR", f"ID  - {ref_id}"]
        if ref.get("title"):
            lines.append(f"TI  - {_ris_clean(ref['title'])}")
        for a in _extract_authors(ref):
            full = _ris_clean(f"{a['family']}, {a['given']}".strip(", "))
            if full:
                lines.append(f"AU  - {full}")
        if ref.get("journal"):
            lines.append(f"JO  - {_ris_clean(ref['journal'])}")
        if ref.get("year"):
            lines.append(f"PY  - {ref['year']}")
        if ref.get("volume"):
            lines.append(f"VL  - {ref['volume']}")
        if ref.get("issue"):
            lines.append(f"IS  - {ref['issue']}")
        pages = str(ref.get("pages") or "").strip()
        if pages:
            if "-" in pages:
                sp, ep = pages.split("-", 1)
                if sp.strip():
                    lines.append(f"SP  - {sp.strip()}")
                if ep.strip():
                    lines.append(f"EP  - {ep.strip()}")
            else:
                lines.append(f"SP  - {pages}")
        if ref.get("doi"):
            doi = str(ref["doi"])
            lines.append(f"DO  - {doi}")
            lines.append(f"UR  - https://doi.org/{doi}")

        row = row_map.get(ref_id, {})
        main_path = find_existing_main_pdf(
            ref,
            proj_dir,
            max_id=max_id,
            stored_main_path=str(row.get("main_path") or ""),
        )
        if main_path is not None:
            try:
                rel = main_path.resolve().relative_to(proj_dir.resolve()).as_posix()
            except Exception:
                rel = main_path.as_posix()
            lines.append(f"L1  - {rel}")

        si_raw = row.get("si_paths") or row.get("si_paths_json") or ""
        si_list: list[str] = []
        if isinstance(si_raw, list):
            si_list = [str(x) for x in si_raw if x]
        elif isinstance(si_raw, str) and si_raw.strip():
            try:
                parsed = json.loads(si_raw)
                if isinstance(parsed, list):
                    si_list = [str(x) for x in parsed if x]
            except json.JSONDecodeError:
                pass
        existing_si = find_existing_si_assets(
            ref,
            proj_dir,
            max_id=max_id,
            stored_si_paths=si_list,
        )
        emitted_si: list[str] = []
        for p in existing_si:
            try:
                rel = p.resolve().relative_to(proj_dir.resolve()).as_posix()
            except Exception:
                rel = p.as_posix()
            if rel not in emitted_si:
                emitted_si.append(rel)
        if not emitted_si:
            emitted_si = si_list
        for sp in emitted_si:
            lines.append(f"L1  - {sp}")

        lines.append("ER  - ")
        blocks.append("\n".join(lines))

    content = "\n\n".join(blocks) + ("\n" if blocks else "")
    return atomic_write_text(dest, content, encoding="utf-8")


__all__ = [
    "export_bibtex",
    "export_ris",
]
