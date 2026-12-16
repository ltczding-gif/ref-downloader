"""Zotero RDF XML exporter (``zotero_import.rdf``) with parent metadata, main PDF, and all SI attachments."""

from __future__ import annotations

import json
import mimetypes
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Optional, Union

from ref_downloader.state import (
    atomic_write_text,
    find_existing_main_pdf,
    find_existing_si_assets,
)

RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
ZOTERO_NS = "http://www.zotero.org/namespaces/export#"
DC_NS = "http://purl.org/dc/elements/1.1/"
DCTERMS_NS = "http://purl.org/dc/terms/"
BIB_NS = "http://purl.org/net/biblio#"
FOAF_NS = "http://xmlns.com/foaf/0.1/"
LINK_NS = "http://purl.org/rss/1.0/modules/link/"
PRISM_NS = "http://prismstandard.org/namespaces/1.2/basic/"

EXPLICIT_MIME_MAP: dict[str, str] = {
    ".pdf": "application/pdf",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
    ".zip": "application/zip",
    ".rar": "application/vnd.rar",
    ".7z": "application/x-7z-compressed",
    ".tar": "application/x-tar",
    ".gz": "application/gzip",
    ".csv": "text/csv",
    ".txt": "text/plain",
    ".cif": "chemical/x-cif",
    ".mol": "chemical/x-mdl-molfile",
    ".xyz": "chemical/x-xyz",
    ".mp4": "video/mp4",
    ".avi": "video/x-msvideo",
    ".mov": "video/quicktime",
}


_XML_INVALID_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f\ud800-\udfff\ufffe\uffff]")


def _xml_clean(value: Any) -> str:
    """Strip characters forbidden in XML 1.0 (control chars, surrogates, non-characters)."""
    if value is None:
        return ""
    return _XML_INVALID_RE.sub("", str(value))


def _sanitize_xml_tree(elem: ET.Element) -> None:
    if elem.text:
        elem.text = _xml_clean(elem.text)
    if elem.tail:
        elem.tail = _xml_clean(elem.tail)
    if elem.attrib:
        for k, v in list(elem.attrib.items()):
            elem.attrib[k] = _xml_clean(v)
    for child in elem:
        _sanitize_xml_tree(child)


def guess_mime_type(path: Path) -> str:
    """Resolve MIME type via ``mimetypes.guess_type`` + explicit academic fallback map."""
    ext = path.suffix.lower()
    if ext in EXPLICIT_MIME_MAP:
        return EXPLICIT_MIME_MAP[ext]
    guessed, _ = mimetypes.guess_type(str(path))
    if guessed:
        return guessed
    return "application/octet-stream"


def _relative_resource_path(file_path: Path, base_dir: Path) -> str:
    """Compute a forward-slash relative path from *base_dir*, or a ``file://`` URI across drives."""
    resolved_file = file_path.resolve()
    try:
        rel = os.path.relpath(resolved_file, base_dir.resolve())
        return Path(rel).as_posix()
    except ValueError:
        return resolved_file.as_uri()
    except Exception:
        try:
            return resolved_file.as_uri()
        except ValueError:
            return file_path.as_posix()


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


def _extract_si_paths_from_row(row: dict[str, Any]) -> list[str]:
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


def _parse_authors(ref: dict[str, Any]) -> list[dict[str, str]]:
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


def export_zotero_rdf(
    refs: list[dict[str, Any]],
    store_rows: Union[list[dict[str, Any]], dict[int, dict[str, Any]], None],
    project_dir: Path,
    output_path: Optional[Path] = None,
) -> Path:
    """Export valid Zotero RDF XML (``zotero_import.rdf``) with main PDF and all SI attachments."""
    proj_dir = Path(project_dir)
    dest = Path(output_path) if output_path is not None else (proj_dir / "zotero_import.rdf")
    base_dir = dest.parent

    # Register namespace prefixes cleanly for Zotero compatibility
    ET.register_namespace("rdf", RDF_NS)
    ET.register_namespace("zotero", ZOTERO_NS)
    ET.register_namespace("dc", DC_NS)
    ET.register_namespace("dcterms", DCTERMS_NS)
    ET.register_namespace("bib", BIB_NS)
    ET.register_namespace("foaf", FOAF_NS)
    ET.register_namespace("link", LINK_NS)
    ET.register_namespace("prism", PRISM_NS)

    root = ET.Element(f"{{{RDF_NS}}}RDF")
    row_map = _normalize_store_rows(store_rows)
    sorted_refs = sorted(refs, key=lambda r: int(r["id"]))
    max_id = max((int(r["id"]) for r in sorted_refs), default=99)

    attachment_nodes: list[ET.Element] = []

    for ref in sorted_refs:
        ref_id = int(ref["id"])
        doi = _xml_clean(ref.get("doi") or "").strip()
        about_uri = f"https://doi.org/{doi}" if doi else f"#ref_{ref_id}"

        article = ET.SubElement(root, f"{{{BIB_NS}}}Article", {f"{{{RDF_NS}}}about": about_uri})
        ET.SubElement(article, f"{{{ZOTERO_NS}}}itemType").text = "journalArticle"

        title = _xml_clean(ref.get("title") or ref.get("label") or f"Ref {ref_id}")
        ET.SubElement(article, f"{{{DC_NS}}}title").text = title

        authors = _parse_authors(ref)
        if authors:
            bib_authors = ET.SubElement(article, f"{{{BIB_NS}}}authors")
            seq = ET.SubElement(bib_authors, f"{{{RDF_NS}}}Seq")
            for a in authors:
                fam = _xml_clean(a.get("family") or "").strip()
                giv = _xml_clean(a.get("given") or "").strip()
                if not fam and not giv:
                    continue
                li = ET.SubElement(seq, f"{{{RDF_NS}}}li")
                person = ET.SubElement(li, f"{{{FOAF_NS}}}Person")
                if fam:
                    ET.SubElement(person, f"{{{FOAF_NS}}}surname").text = fam
                if giv:
                    ET.SubElement(person, f"{{{FOAF_NS}}}givenName").text = giv

        if doi:
            ET.SubElement(article, f"{{{DC_NS}}}identifier").text = f"DOI {doi}"

        journal = _xml_clean(ref.get("journal") or "").strip()
        volume = _xml_clean(ref.get("volume") or "").strip()
        issue = _xml_clean(ref.get("issue") or "").strip()
        pages = _xml_clean(ref.get("pages") or "").strip()
        year = int(ref.get("year") or 0)

        if journal:
            ET.SubElement(article, f"{{{PRISM_NS}}}publicationName").text = journal
            is_part_of = ET.SubElement(article, f"{{{DCTERMS_NS}}}isPartOf")
            journal_el = ET.SubElement(is_part_of, f"{{{BIB_NS}}}Journal")
            if volume:
                ET.SubElement(journal_el, f"{{{PRISM_NS}}}volume").text = volume
            if issue:
                ET.SubElement(journal_el, f"{{{PRISM_NS}}}number").text = issue
            ET.SubElement(journal_el, f"{{{DC_NS}}}title").text = journal

        if year:
            ET.SubElement(article, f"{{{DC_NS}}}date").text = str(year)
        if volume:
            ET.SubElement(article, f"{{{BIB_NS}}}volume").text = volume
        if pages:
            ET.SubElement(article, f"{{{BIB_NS}}}pages").text = pages

        row = row_map.get(ref_id, {})
        stored_main = str(row.get("main_path") or "")
        main_path = find_existing_main_pdf(
            ref,
            proj_dir,
            max_id=max_id,
            stored_main_path=stored_main,
        )
        if main_path is None and stored_main:
            cand = Path(stored_main)
            if not cand.is_absolute():
                cand = proj_dir / cand
            if cand.exists():
                main_path = cand

        stored_si = _extract_si_paths_from_row(row)
        si_paths = find_existing_si_assets(
            ref,
            proj_dir,
            max_id=max_id,
            stored_si_paths=stored_si,
        )
        if not si_paths and stored_si:
            for sp in stored_si:
                cand = Path(sp)
                if not cand.is_absolute():
                    cand = proj_dir / cand
                if cand.exists() and cand not in si_paths:
                    si_paths.append(cand)

        if main_path is not None:
            att_id = f"#att_{ref_id}_main"
            ET.SubElement(article, f"{{{LINK_NS}}}link", {f"{{{RDF_NS}}}resource": att_id})
            att = ET.Element(f"{{{ZOTERO_NS}}}Attachment", {f"{{{RDF_NS}}}about": att_id})
            ET.SubElement(att, f"{{{ZOTERO_NS}}}itemType").text = "attachment"
            ET.SubElement(att, f"{{{ZOTERO_NS}}}linkMode").text = "imported_file"
            ET.SubElement(
                att,
                f"{{{RDF_NS}}}resource",
                {f"{{{RDF_NS}}}resource": _relative_resource_path(main_path, base_dir)},
            )
            ET.SubElement(att, f"{{{DC_NS}}}title").text = main_path.name
            ET.SubElement(att, f"{{{LINK_NS}}}type").text = guess_mime_type(main_path)
            attachment_nodes.append(att)

        for idx, si_path in enumerate(si_paths, 1):
            att_id = f"#att_{ref_id}_si_{idx}"
            ET.SubElement(article, f"{{{LINK_NS}}}link", {f"{{{RDF_NS}}}resource": att_id})
            att = ET.Element(f"{{{ZOTERO_NS}}}Attachment", {f"{{{RDF_NS}}}about": att_id})
            ET.SubElement(att, f"{{{ZOTERO_NS}}}itemType").text = "attachment"
            ET.SubElement(att, f"{{{ZOTERO_NS}}}linkMode").text = "imported_file"
            ET.SubElement(
                att,
                f"{{{RDF_NS}}}resource",
                {f"{{{RDF_NS}}}resource": _relative_resource_path(si_path, base_dir)},
            )
            ET.SubElement(att, f"{{{DC_NS}}}title").text = si_path.name
            ET.SubElement(att, f"{{{LINK_NS}}}type").text = guess_mime_type(si_path)
            attachment_nodes.append(att)

    for att in attachment_nodes:
        root.append(att)

    _sanitize_xml_tree(root)
    ET.indent(root, space="  ")
    xml_body = ET.tostring(root, encoding="unicode")
    full_xml = '<?xml version="1.0" encoding="utf-8"?>\n' + xml_body + "\n"
    return atomic_write_text(dest, full_xml, encoding="utf-8")


__all__ = [
    "EXPLICIT_MIME_MAP",
    "export_zotero_rdf",
    "guess_mime_type",
]
