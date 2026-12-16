"""Read-only Zotero SQLite snapshot indexing, collection reading, and pre-download dedup."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional
from urllib.parse import unquote, urlparse

from ref_downloader.config import Config, load_config
from ref_downloader.models import normalize_doi
from ref_downloader.state import STATUS_ALREADY_EXISTS, part_path_for, ref_output_paths


@contextmanager
def _readonly_zotero_conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Copy ``zotero.sqlite`` (+ WAL/SHM if present) to a temp dir and open read-only."""
    src = Path(db_path).expanduser()
    if not src.is_file():
        raise FileNotFoundError(f"Zotero SQLite DB not found: {src}")

    tmp_dir = Path(tempfile.mkdtemp(prefix="refdl_zot_"))
    tmp_db = tmp_dir / "zotero.sqlite"
    try:
        shutil.copy2(src, tmp_db)
        for suffix in ("-wal", "-shm"):
            side = Path(f"{src}{suffix}")
            if side.is_file():
                shutil.copy2(side, Path(f"{tmp_db}{suffix}"))
        conn = sqlite3.connect(f"file:{tmp_db}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _resolve_zotero_storage_dir(db_path: Path, storage_dir: Optional[Path]) -> Optional[Path]:
    if storage_dir is not None and str(storage_dir).strip():
        p = Path(storage_dir).expanduser()
        if p.is_dir():
            return p
    candidate = Path(db_path).expanduser().parent / "storage"
    return candidate if candidate.is_dir() else None


_PREF_RE_TEMPLATE = r'user_pref\(\s*"{key}"\s*,\s*("(?:[^"\\]|\\.)*")\s*\)'


def _zotero_profile_prefs_files() -> list[Path]:
    """Return candidate Zotero ``prefs.js`` files across Windows/macOS/Linux profile roots."""
    roots: list[Path] = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        roots.append(Path(appdata) / "Zotero" / "Zotero" / "Profiles")
    home = Path.home()
    roots.append(home / "Library" / "Application Support" / "Zotero" / "Profiles")
    roots.append(home / ".zotero" / "zotero")
    roots.append(home / ".var" / "app" / "org.zotero.Zotero" / ".zotero" / "zotero")
    out: list[Path] = []
    for root in roots:
        try:
            if not root.is_dir():
                continue
            for prof in sorted(root.iterdir()):
                prefs = prof / "prefs.js"
                if prefs.is_file():
                    out.append(prefs)
        except OSError:
            continue
    return out


def _read_js_pref(text: str, key: str) -> str:
    m = re.search(_PREF_RE_TEMPLATE.format(key=re.escape(key)), text)
    if not m:
        return ""
    try:
        return str(json.loads(m.group(1)))
    except (ValueError, TypeError):
        return m.group(1).strip('"')


def detect_zotero_base_attachment_path(
    db_path: Optional[Path] = None,
    *,
    prefs_files: Optional[list[Path]] = None,
) -> Optional[Path]:
    """Auto-detect Zotero's Linked Attachment Base Directory from profile ``prefs.js`` (read-only).

    Prefers the profile whose ``extensions.zotero.dataDir`` matches *db_path*'s directory.
    """
    files = prefs_files if prefs_files is not None else _zotero_profile_prefs_files()
    db_dir = ""
    if db_path is not None:
        try:
            db_dir = os.path.normcase(str(Path(db_path).expanduser().resolve().parent))
        except OSError:
            db_dir = ""

    fallback: Optional[Path] = None
    for prefs in files:
        try:
            text = prefs.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        base = _read_js_pref(text, "extensions.zotero.baseAttachmentPath")
        if not base:
            continue
        base_path = Path(base).expanduser()
        if not base_path.is_dir():
            continue
        data_dir = _read_js_pref(text, "extensions.zotero.dataDir")
        if db_dir and data_dir:
            try:
                if os.path.normcase(str(Path(data_dir).expanduser().resolve())) == db_dir:
                    return base_path
            except OSError:
                pass
        if fallback is None:
            fallback = base_path
    return fallback


def resolve_zotero_base_dir(configured: str, db_path: Optional[Path]) -> Optional[Path]:
    """Explicit ``[zotero].base_attachment_path`` wins; otherwise auto-detect from prefs.js."""
    raw = (configured or "").strip()
    if raw:
        p = Path(os.path.expandvars(raw)).expanduser()
        return p if p.is_dir() else None
    return detect_zotero_base_attachment_path(db_path)


def _resolve_attachment_path(
    raw_path: str,
    attachment_key: str,
    storage_dir: Optional[Path],
    base_dir: Optional[Path] = None,
) -> Optional[Path]:
    val = (raw_path or "").strip()
    if not val:
        return None
    if val.startswith("attachments:"):
        # Linked file relative to Zotero's "Linked Attachment Base Directory"
        if base_dir is None:
            return None
        rel = val[len("attachments:") :].lstrip("/\\")
        cand = Path(base_dir) / Path(*[p for p in re.split(r"[\\/]+", rel) if p])
        return cand if cand.is_file() else None
    if val.startswith("storage:"):
        rel = val[len("storage:") :].lstrip("/\\")
        if storage_dir is None:
            return None
        # Standard Zotero format: storage:<filename> under <storage_dir>/<attachment_key>/<filename>
        direct = storage_dir / attachment_key / rel
        if direct.is_file():
            return direct
        # Fallback if rel already includes key
        alt = storage_dir / rel
        if alt.is_file():
            return alt
        return None
    if val.startswith("file://"):
        parsed = urlparse(val)
        raw_p = unquote(parsed.path or "")
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            raw_p = f"//{parsed.netloc}{raw_p}"
        elif os.name == "nt" and re.match(r"^/[A-Za-z]:", raw_p):
            raw_p = raw_p[1:]
        local = Path(raw_p)
        return local if local.is_file() else None
    p = Path(val).expanduser()
    return p if p.is_file() else None


def index_zotero_pdfs(
    db_path: Path,
    storage_dir: Optional[Path] = None,
    base_dir: Optional[Path] = None,
    *,
    auto_detect_base: bool = True,
) -> dict[str, list[Path]]:
    """Index ``{normalized_doi -> list[Path]}`` of existing PDF attachments (read-only snapshot)."""
    eff_db = Path(db_path).expanduser()
    if not eff_db.is_file():
        return {}
    eff_storage = _resolve_zotero_storage_dir(eff_db, storage_dir)
    eff_base = base_dir if base_dir is not None else (
        detect_zotero_base_attachment_path(eff_db) if auto_detect_base else None
    )

    index: dict[str, list[Path]] = {}
    with _readonly_zotero_conn(eff_db) as conn:
        rows = conn.execute(
            """
            SELECT
                dv.value AS doi,
                att.path AS att_path,
                att.contentType AS content_type,
                att_item.key AS att_key
            FROM itemData id
            JOIN fields f ON id.fieldID = f.fieldID
            JOIN itemDataValues dv ON id.valueID = dv.valueID
            JOIN itemAttachments att ON att.parentItemID = id.itemID
            JOIN items att_item ON att_item.itemID = att.itemID
            LEFT JOIN deletedItems di_parent ON di_parent.itemID = id.itemID
            LEFT JOIN deletedItems di_att ON di_att.itemID = att.itemID
            WHERE f.fieldName = 'DOI'
              AND di_parent.itemID IS NULL
              AND di_att.itemID IS NULL
              AND (att.contentType = 'application/pdf' OR LOWER(COALESCE(att.path, '')) LIKE '%.pdf')
            """
        ).fetchall()

        for row in rows:
            doi_norm = normalize_doi(str(row["doi"] or ""))
            if not doi_norm:
                continue
            resolved = _resolve_attachment_path(
                str(row["att_path"] or ""),
                str(row["att_key"] or ""),
                eff_storage,
                eff_base,
            )
            if resolved is not None and resolved.is_file():
                bucket = index.setdefault(doi_norm, [])
                if resolved not in bucket:
                    bucket.append(resolved)
    return index


def read_zotero_collection_items(
    db_path: Path,
    storage_dir: Optional[Path],
    collection_name: str,
    base_dir: Optional[Path] = None,
    *,
    auto_detect_base: bool = True,
) -> list[dict[str, Any]]:
    """Read items in a Zotero collection (case-insensitive name match) via read-only snapshot."""
    eff_db = Path(db_path).expanduser()
    if not eff_db.is_file():
        return []
    eff_storage = _resolve_zotero_storage_dir(eff_db, storage_dir)
    eff_base = base_dir if base_dir is not None else (
        detect_zotero_base_attachment_path(eff_db) if auto_detect_base else None
    )
    target = (collection_name or "").strip().lower()
    if not target:
        return []

    items_out: list[dict[str, Any]] = []
    with _readonly_zotero_conn(eff_db) as conn:
        cols = conn.execute(
            """
            SELECT c.collectionID, c.collectionName
            FROM collections c
            LEFT JOIN deletedCollections dc ON dc.collectionID = c.collectionID
            WHERE dc.collectionID IS NULL
            """
        ).fetchall()
        matched_ids = [
            int(c["collectionID"])
            for c in cols
            if str(c["collectionName"] or "").strip().lower() == target
        ]
        if not matched_ids:
            return []

        placeholders = ",".join("?" for _ in matched_ids)
        item_rows = conn.execute(
            f"""
            SELECT DISTINCT i.itemID, i.key
            FROM collectionItems ci
            JOIN items i ON i.itemID = ci.itemID
            LEFT JOIN deletedItems di ON di.itemID = i.itemID
            WHERE ci.collectionID IN ({placeholders})
              AND di.itemID IS NULL
            ORDER BY i.itemID ASC
            """,
            matched_ids,
        ).fetchall()

        for ir in item_rows:
            item_id = int(ir["itemID"])
            field_rows = conn.execute(
                """
                SELECT f.fieldName, dv.value
                FROM itemData id
                JOIN fields f ON id.fieldID = f.fieldID
                JOIN itemDataValues dv ON id.valueID = dv.valueID
                WHERE id.itemID = ?
                """,
                (item_id,),
            ).fetchall()
            meta = {str(fr["fieldName"]): str(fr["value"] or "") for fr in field_rows}

            creator_rows = conn.execute(
                """
                SELECT c.firstName, c.lastName
                FROM itemCreators ic
                JOIN creators c ON c.creatorID = ic.creatorID
                WHERE ic.itemID = ?
                ORDER BY ic.orderIndex ASC
                """,
                (item_id,),
            ).fetchall()
            authors = ", ".join(
                f"{cr['lastName'] or ''} {cr['firstName'] or ''}".strip()
                for cr in creator_rows
                if (cr["lastName"] or cr["firstName"])
            )

            att_rows = conn.execute(
                """
                SELECT att.path, att_item.key AS att_key
                FROM itemAttachments att
                JOIN items att_item ON att_item.itemID = att.itemID
                LEFT JOIN deletedItems di ON di.itemID = att.itemID
                WHERE att.parentItemID = ? AND di.itemID IS NULL
                """,
                (item_id,),
            ).fetchall()
            attachments: list[str] = []
            for ar in att_rows:
                p = _resolve_attachment_path(
                    str(ar["path"] or ""),
                    str(ar["att_key"] or ""),
                    eff_storage,
                    eff_base,
                )
                if p is not None:
                    attachments.append(str(p))

            date_str = meta.get("date", "")
            m_yr = re.search(r"\b(19\d{2}|20\d{2})\b", date_str)
            year = int(m_yr.group(1)) if m_yr else 0

            items_out.append(
                {
                    "item_id": item_id,
                    "key": str(ir["key"] or ""),
                    "doi": normalize_doi(meta.get("DOI", "")),
                    "title": meta.get("title", ""),
                    "journal": meta.get("publicationTitle", ""),
                    "year": year,
                    "authors": authors,
                    "attachments": attachments,
                }
            )

    return items_out


def _link_or_copy_file(src: Path, dest: Path, *, mode: str) -> str:
    """Link (hardlink -> symlink -> copy2 fallback) or copy *src* into *dest*."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        return "already_on_disk"

    if mode == "link":
        try:
            os.link(src, dest)
            return "hardlinked"
        except OSError:
            try:
                os.symlink(src, dest)
                return "symlinked"
            except OSError:
                pass

    part = part_path_for(dest)
    try:
        shutil.copy2(src, part)
        os.replace(part, dest)
        return "copied"
    finally:
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass


# Token-boundary SI markers. Bare substrings ("supp" in "supply", "-si" in
# "one-size"/"in-situ") must NOT match, while publisher SI names such as
# ``ja6c11994_si_001.pdf``, ``41467_..._MOESM1_ESM.pdf``, ``1-s2.0-...-mmc1.pdf``,
# ``pone.0123456.s001.pdf`` and "Supporting Information.pdf" must.
_SI_FILENAME_RE = re.compile(
    r"(?:"
    r"(?:^|[_\-.])(?:e?si)(?=$|[_\-.\d])"  # _si / -si_001 / .esi (not after a space: 'Si nanowires')
    r"|(?:^|[_\-.])(?:supp|suppl|supplement|supplementary|supplemental|supporting|appendix)(?=$|[_\-.\s\d])"
    r"|(?:supporting|supplementary|supplemental)[\s_\-]*(?:info|information|materials?|data|files?)\b"
    r"|(?:^|[_\-.])moesm\d*(?=$|[_\-.])"
    r"|(?:^|[_\-.])esm(?=$|[_\-.\d])"
    r"|(?:^|[_\-.])mmc\d+(?=$|[_\-.])"
    r"|(?:^|[_\-.])sup[_\-]\d{3,4}(?=$|[_\-.])"  # Wiley: anie2023xxxx-sup-0001-...
    r"|(?:^|\.)s\d{3}(?=$|[_\-.])"
    r")",
    re.IGNORECASE,
)


def _is_si_filename(path: Path) -> bool:
    return bool(_SI_FILENAME_RE.search(path.stem))


def apply_zotero_dedup(
    refs: list[dict[str, Any]],
    project_dir: Path,
    *,
    cfg: Optional[Config] = None,
    mode: str = "none",
    layout: str = "split-si",
    main_only: bool = False,
    db_path: Optional[Path] = None,
    storage_dir: Optional[Path] = None,
    store: Any = None,
    max_id: Optional[int] = None,
) -> dict[str, Any]:
    """Check Zotero SQLite before downloading and apply ``none|skip|si-only|link|copy``."""
    eff_mode = (mode or "none").strip().lower()
    if eff_mode not in ("none", "skip", "si-only", "link", "copy"):
        raise ValueError(f"Unsupported zotero_dedup mode: {mode}")

    decisions: dict[int, dict[str, Any]] = {}
    if eff_mode == "none":
        for r in refs:
            decisions[int(r["id"])] = {
                "matched": False,
                "zotero_paths": [],
                "skip_main": False,
                "skip_si": main_only,
                "dest_path": None,
                "action": "none",
            }
        return {"mode": eff_mode, "matched_count": 0, "decisions": decisions}

    eff_cfg = cfg or load_config()
    eff_db = Path(db_path or eff_cfg.zotero.db_path).expanduser() if (db_path or eff_cfg.zotero.db_path) else None
    eff_storage = (
        Path(storage_dir or eff_cfg.zotero.storage_dir).expanduser()
        if (storage_dir or eff_cfg.zotero.storage_dir)
        else None
    )
    eff_base = resolve_zotero_base_dir(getattr(eff_cfg.zotero, "base_attachment_path", ""), eff_db) if eff_db else None

    doi_index = (
        index_zotero_pdfs(eff_db, eff_storage, eff_base, auto_detect_base=False)
        if (eff_db and eff_db.is_file())
        else {}
    )
    eff_max_id = max_id if max_id is not None else max((int(r["id"]) for r in refs), default=99)

    matched_count = 0
    for ref in refs:
        ref_id = int(ref["id"])
        doi_norm = normalize_doi(str(ref.get("doi") or ""))
        z_paths = doi_index.get(doi_norm, []) if doi_norm else []
        if not z_paths:
            decisions[ref_id] = {
                "matched": False,
                "zotero_paths": [],
                "skip_main": False,
                "skip_si": main_only,
                "dest_path": None,
                "action": "miss",
            }
            continue

        matched_count += 1
        main_candidates = [p for p in z_paths if not _is_si_filename(p)]
        si_candidates = [p for p in z_paths if _is_si_filename(p)]
        if not main_candidates:
            # Only SI attachments in Zotero: the main PDF is still missing, so it must
            # be downloaded normally (never promote an SI file to the main PDF).
            decisions[ref_id] = {
                "matched": True,
                "zotero_paths": z_paths,
                "skip_main": False,
                "skip_si": main_only,
                "dest_path": None,
                "action": "si_only_in_zotero",
            }
            continue
        primary_src = main_candidates[0]

        dest_main, _ = ref_output_paths(ref, project_dir, layout=layout, max_id=eff_max_id)
        dest_written: Optional[Path] = None
        action = eff_mode

        if eff_mode in ("link", "copy"):
            action = _link_or_copy_file(primary_src, dest_main, mode=eff_mode)
            dest_written = dest_main
            skip_main = True
            skip_si = main_only
        elif eff_mode == "si-only":
            skip_main = True
            skip_si = False
        else:  # skip
            skip_main = True
            skip_si = main_only or bool(si_candidates)

        if store is not None:
            reused_si = si_candidates if eff_mode == "skip" and not main_only else []
            si_status = f"{STATUS_ALREADY_EXISTS} (zotero)" if reused_si else ("skipped_zotero" if skip_si else "")
            size_kb = (dest_written.stat().st_size // 1024) if (dest_written and dest_written.exists()) else (primary_src.stat().st_size // 1024)
            store.upsert_ref_result(
                {
                    "id": ref_id,
                    "doi": ref.get("doi") or "",
                    "label": ref.get("label") or "",
                    "publisher": ref.get("publisher") or "",
                    "pdf_status": f"{STATUS_ALREADY_EXISTS} (zotero_{action}, {size_kb} KB)",
                    "si_status": si_status,
                    "main_path": str(dest_written or primary_src),
                    "si_paths": [str(path) for path in reused_si],
                    "backend_used": "zotero_dedup",
                }
            )

        decisions[ref_id] = {
            "matched": True,
            "zotero_paths": z_paths,
            "skip_main": skip_main,
            "skip_si": skip_si,
            "dest_path": dest_written,
            "action": action,
        }

    return {"mode": eff_mode, "matched_count": matched_count, "decisions": decisions}


__all__ = [
    "apply_zotero_dedup",
    "detect_zotero_base_attachment_path",
    "index_zotero_pdfs",
    "read_zotero_collection_items",
    "resolve_zotero_base_dir",
]
