"""Runtime persistence: SQLite WAL RunStore, atomic .part staging, and CSV report."""

from __future__ import annotations

import csv
import json
import os
import re
import shutil
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional, Union

from ref_downloader.models import build_output_stem, sanitize_filename_part
from ref_downloader.publishers.registry import publisher_strategy

STATUS_DOWNLOADED = "downloaded"
STATUS_FAILED = "failed_auto"
STATUS_MANUAL = "manual_pending"
STATUS_ALREADY_EXISTS = "already_exists"
STATUS_NOT_FOUND = "not_found"
STATUS_MANUAL_RESOLVED = "manual_resolved"
STATUS_IGNORED = "ignored"

SI_ASSET_EXTENSIONS: tuple[str, ...] = (
    ".pdf",
    ".docx",
    ".doc",
    ".xlsx",
    ".xls",
    ".csv",
    ".zip",
    ".rar",
    ".7z",
    ".tar",
    ".gz",
    ".cif",
    ".mol",
    ".xyz",
    ".mp4",
    ".avi",
    ".mov",
    ".txt",
)

TEMP_PART_SUFFIXES = {".part", ".crdownload", ".tmp"}

REPORT_FIELDNAMES: list[str] = [
    "id",
    "label",
    "doi",
    "publisher",
    "pdf_status",
    "si_status",
    "main_path",
    "si_paths",
    "oa_source",
    "backend_used",
    "ref_started_at",
    "ref_finished_at",
    "ref_duration_s",
    "pdf_history",
    "si_history",
    "retry_count",
    "session_restarts",
    "session_last_error",
    "publisher_strategy",
    "publisher_support",
    "publisher_min_test",
]


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def append_history_text(existing: str, status: str) -> str:
    status = (status or "").strip()
    if not status:
        return existing or ""
    parts = [p.strip() for p in (existing or "").split(" || ") if p.strip()]
    if not parts or parts[-1] != status:
        parts.append(status)
    return " || ".join(parts)


# ── Atomic file & .part staging helpers ───────────────────────────────────────

def part_path_for(dest: Path) -> Path:
    """Return the temporary ``.part`` staging path adjacent to *dest*."""
    return dest.with_name(f"{dest.name}.part")


def cleanup_part_file(path: Path) -> None:
    """Delete a ``.part`` staging file (or *path* itself if it ends with .part)."""
    target = path if path.name.endswith(".part") else part_path_for(path)
    try:
        if target.exists():
            target.unlink()
    except OSError:
        pass


def finalize_part_file(part_path: Path, dest: Path) -> Path:
    """Atomically promote *part_path* to *dest* using ``os.replace()``."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.replace(part_path, dest)
    return dest


def atomic_write_bytes(dest: Path, data: bytes) -> Path:
    """Write *data* to ``<dest>.part`` and atomically move into *dest*."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = part_path_for(dest)
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, dest)
        return dest
    except Exception:
        cleanup_part_file(tmp)
        raise


def atomic_write_text(dest: Path, text: str, encoding: str = "utf-8") -> Path:
    """Write *text* atomically via ``<dest>.tmp`` + ``os.replace()``."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        with open(tmp, "w", encoding=encoding, newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, dest)
        return dest
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


# ── Output layout & legacy zero-pad file discovery ────────────────────────────

def ref_output_paths(
    ref: dict[str, Any],
    project_dir: Path,
    *,
    layout: str = "split-si",
    max_id: int = 99,
) -> tuple[Path, Path]:
    """Return ``(main_pdf_path, si_base_path_without_ext)`` for *ref* in *layout*."""
    ref_id = int(ref["id"])
    label = str(ref.get("label") or f"Ref{ref_id:02d}")
    safe_label = sanitize_filename_part(label, max_len=120) or f"Ref{ref_id:02d}"
    stem = build_output_stem(ref_id, safe_label, max_id=max_id)

    norm_layout = (layout or "split-si").strip().lower()
    if norm_layout == "per-paper":
        paper_dir = project_dir / stem
        return paper_dir / f"{safe_label}.pdf", paper_dir / "SI" / f"{safe_label}_SI"
    if norm_layout == "flat":
        return project_dir / f"{stem}.pdf", project_dir / f"{stem}_SI"
    # Default: split-si
    return project_dir / "main" / f"{stem}.pdf", project_dir / "si" / f"{stem}_SI"


def _stem_variants(ref_id: int, label: str, max_id: int = 99) -> list[str]:
    safe_label = sanitize_filename_part(label, max_len=120) or f"Ref{ref_id:02d}"
    widths = sorted({max(2, len(str(max(1, max_id)))), 1, 2, 3, 4})
    variants: list[str] = []
    for w in widths:
        prefix = str(ref_id) if w == 1 else f"{ref_id:0{w}d}"
        cand = f"{prefix}_{safe_label}"
        if cand not in variants:
            variants.append(cand)
        if label and label != safe_label:
            raw_cand = f"{prefix}_{label}"
            if raw_cand not in variants:
                variants.append(raw_cand)
    return variants


def candidate_main_pdf_paths(
    ref: dict[str, Any],
    project_dir: Path,
    *,
    layout: str = "split-si",
    max_id: int = 99,
    stored_main_path: str = "",
) -> list[Path]:
    """Generate ordered candidate paths for an existing main PDF across layouts & zero-paddings."""
    candidates: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        if p not in seen:
            seen.add(p)
            candidates.append(p)

    if stored_main_path:
        sp = Path(stored_main_path)
        _add(sp if sp.is_absolute() else (project_dir / sp))

    primary_main, _ = ref_output_paths(ref, project_dir, layout=layout, max_id=max_id)
    _add(primary_main)

    ref_id = int(ref["id"])
    label = str(ref.get("label") or f"Ref{ref_id:02d}")
    safe_label = sanitize_filename_part(label, max_len=120) or f"Ref{ref_id:02d}"

    for stem in _stem_variants(ref_id, label, max_id=max_id):
        _add(project_dir / "main" / f"{stem}.pdf")
        _add(project_dir / f"{stem}.pdf")
        _add(project_dir / stem / f"{safe_label}.pdf")
        if label and label != safe_label:
            _add(project_dir / stem / f"{label}.pdf")

    return candidates


def find_existing_main_pdf(
    ref: dict[str, Any],
    project_dir: Path,
    *,
    layout: str = "split-si",
    max_id: int = 99,
    stored_main_path: str = "",
) -> Optional[Path]:
    """Locate an existing main PDF across configured layout, RunStore path, and legacy flat paths."""
    for candidate in candidate_main_pdf_paths(
        ref,
        project_dir,
        layout=layout,
        max_id=max_id,
        stored_main_path=stored_main_path,
    ):
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    return None


def _collect_si_files_for_base(base: Path) -> list[Path]:
    found: list[Path] = []
    if not base.parent.exists():
        return found
    stem_re = re.compile(rf"^{re.escape(base.name)}(?:_\d+)?$")
    for path in sorted(base.parent.iterdir(), key=lambda p: p.name):
        if not path.is_file():
            continue
        if path.suffix.lower() in TEMP_PART_SUFFIXES:
            continue
        if not path.name.startswith(base.name):
            continue
        # Match `<base>.<ext>` or `<base>_<n>.<ext>`
        if stem_re.match(path.stem):
            found.append(path)
    return found


def find_existing_si_assets(
    ref_or_base: Union[dict[str, Any], Path],
    project_dir: Optional[Path] = None,
    *,
    layout: str = "split-si",
    max_id: int = 99,
    stored_si_paths: Optional[Iterable[str]] = None,
) -> list[Path]:
    """Locate all existing SI asset files for a ref or SI base path across layouts & zero-paddings."""
    found: list[Path] = []
    seen: set[Path] = set()

    def _add_if_valid(p: Path) -> None:
        if p.is_file() and p.suffix.lower() not in TEMP_PART_SUFFIXES and p not in seen:
            seen.add(p)
            found.append(p)

    if isinstance(ref_or_base, Path):
        base = ref_or_base
        bases = [base]
        match = re.match(r"^(\d+)_(.+)_SI$", base.name)
        if match:
            ref_id = int(match.group(1))
            suffix = match.group(2)
            for prefix in (str(ref_id), f"{ref_id:02d}", f"{ref_id:03d}", f"{ref_id:04d}"):
                b = base.parent / f"{prefix}_{suffix}_SI"
                if b not in bases:
                    bases.append(b)
        for b in bases:
            for p in _collect_si_files_for_base(b):
                _add_if_valid(p)
        return found

    if project_dir is None:
        raise ValueError("project_dir is required when ref_or_base is a ref dict")

    ref = ref_or_base
    if stored_si_paths:
        for raw_p in stored_si_paths:
            if not raw_p:
                continue
            sp = Path(raw_p)
            _add_if_valid(sp if sp.is_absolute() else (project_dir / sp))

    _, primary_si_base = ref_output_paths(ref, project_dir, layout=layout, max_id=max_id)
    ref_id = int(ref["id"])
    label = str(ref.get("label") or f"Ref{ref_id:02d}")
    safe_label = sanitize_filename_part(label, max_len=120) or f"Ref{ref_id:02d}"

    si_bases: list[Path] = [primary_si_base]
    for stem in _stem_variants(ref_id, label, max_id=max_id):
        for b in (
            project_dir / "si" / f"{stem}_SI",
            project_dir / f"{stem}_SI",
            project_dir / stem / "SI" / f"{safe_label}_SI",
        ):
            if b not in si_bases:
                si_bases.append(b)

    for b in si_bases:
        for p in _collect_si_files_for_base(b):
            _add_if_valid(p)

    return found


def find_existing_si_asset(base: Path) -> Optional[Path]:
    """Return the first existing SI file matching *base* (backward-compatible helper)."""
    matches = find_existing_si_assets(base)
    return matches[0] if matches else None


def _rel_path_str(path: Optional[Path], project_dir: Path) -> str:
    if path is None:
        return ""
    try:
        return path.resolve().relative_to(project_dir.resolve()).as_posix()
    except Exception:
        return str(path)


def sync_report_with_existing_files(
    report: list[dict[str, Any]],
    project_dir: Path,
    *,
    layout: str = "split-si",
    max_id: Optional[int] = None,
    store: Optional[RunStore] = None,
) -> list[dict[str, Any]]:
    """Reconcile in-memory report rows against files on disk (configured + legacy + RunStore)."""
    if not report:
        return report

    eff_max_id = max_id if max_id is not None else max(int(r.get("id") or 1) for r in report)

    for row in report:
        ref_id = int(row["id"])
        ref = {
            "id": ref_id,
            "label": row.get("label", ""),
            "doi": row.get("doi", ""),
            "publisher": row.get("publisher", ""),
        }
        stored_row = store.get_ref_result(ref_id) if store is not None else None
        stored_main = (row.get("main_path") or (stored_row or {}).get("main_path") or "")
        stored_si_raw = row.get("si_paths") or (stored_row or {}).get("si_paths_json") or ""
        stored_si_list: list[str] = []
        if isinstance(stored_si_raw, list):
            stored_si_list = [str(x) for x in stored_si_raw]
        elif isinstance(stored_si_raw, str) and stored_si_raw.strip():
            try:
                parsed = json.loads(stored_si_raw)
                if isinstance(parsed, list):
                    stored_si_list = [str(x) for x in parsed]
            except json.JSONDecodeError:
                stored_si_list = [s.strip() for s in stored_si_raw.split(";") if s.strip()]

        had_stale_main = bool((row.get("main_path") or "").strip())
        existing_main = find_existing_main_pdf(
            ref,
            project_dir,
            layout=layout,
            max_id=eff_max_id,
            stored_main_path=stored_main,
        )
        if existing_main is not None:
            row["main_path"] = _rel_path_str(existing_main, project_dir)
            pdf_status = row.get("pdf_status") or ""
            if not any(x in pdf_status for x in ("downloaded", "already_exists")):
                size_kb = existing_main.stat().st_size // 1024
                row["pdf_status"] = f"downloaded ({size_kb} KB)"
                row["pdf_history"] = append_history_text(row.get("pdf_history", ""), row["pdf_status"])
        else:
            row["main_path"] = ""
            if had_stale_main:
                pdf_status_lower = (row.get("pdf_status") or "").strip().lower()
                if any(tok in pdf_status_lower for tok in ("downloaded", "already_exists", "skipped", "copied", "linked")):
                    row["pdf_status"] = "pending"

        had_stale_si = bool(stored_si_list)
        existing_si_list = find_existing_si_assets(
            ref,
            project_dir,
            layout=layout,
            max_id=eff_max_id,
            stored_si_paths=stored_si_list,
        )
        if existing_si_list:
            row["si_paths"] = json.dumps(
                [_rel_path_str(p, project_dir) for p in existing_si_list],
                ensure_ascii=False,
            )
            first_si = existing_si_list[0]
            si_status = row.get("si_status") or ""
            if not any(x in si_status for x in ("downloaded", "already_exists", "non_pdf_asset_saved")):
                size_kb = first_si.stat().st_size // 1024
                if first_si.suffix.lower() == ".pdf":
                    if len(existing_si_list) > 1:
                        row["si_status"] = f"downloaded ({len(existing_si_list)} files, {size_kb} KB)"
                    else:
                        row["si_status"] = f"downloaded ({size_kb} KB)"
                else:
                    row["si_status"] = f"non_pdf_asset_saved ({first_si.suffix.lower()}, {size_kb} KB)"
                row["si_history"] = append_history_text(row.get("si_history", ""), row["si_status"])
        else:
            row["si_paths"] = "[]"
            if had_stale_si:
                si_status_lower = (row.get("si_status") or "").strip().lower()
                if any(tok in si_status_lower for tok in ("downloaded", "already_exists", "non_pdf_asset_saved", "copied", "linked")):
                    row["si_status"] = "not_attempted"

        row.setdefault("oa_source", (stored_row or {}).get("oa_source", "") or "")
        row.setdefault("backend_used", (stored_row or {}).get("backend_used", "") or "")

        strat = publisher_strategy(str(row.get("publisher") or ""))
        row.setdefault("publisher_strategy", strat["family"])
        row.setdefault("publisher_support", strat["support"])
        row.setdefault("publisher_min_test", strat["min_test"])

        if store is not None:
            store.upsert_ref_result(row)

    return report


# ── SQLite WAL RunStore ───────────────────────────────────────────────────────

class RunStore:
    """Crash-safe SQLite WAL runtime store + atomic deterministic CSV persistence."""

    def __init__(self, project_dir: Path, db_name: str = "run_state.sqlite") -> None:
        self.project_dir = Path(project_dir)
        self.project_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.project_dir / db_name
        self._lock = threading.Lock()
        self._csv_lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    project_dir TEXT NOT NULL,
                    layout TEXT NOT NULL,
                    total_refs INTEGER NOT NULL DEFAULT 0,
                    started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'running',
                    meta_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS ref_results (
                    ref_id INTEGER PRIMARY KEY,
                    doi TEXT NOT NULL DEFAULT '',
                    label TEXT NOT NULL DEFAULT '',
                    publisher TEXT NOT NULL DEFAULT '',
                    pdf_status TEXT NOT NULL DEFAULT '',
                    si_status TEXT NOT NULL DEFAULT '',
                    main_path TEXT NOT NULL DEFAULT '',
                    si_paths_json TEXT NOT NULL DEFAULT '[]',
                    oa_source TEXT NOT NULL DEFAULT '',
                    backend_used TEXT NOT NULL DEFAULT '',
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    session_restarts INTEGER NOT NULL DEFAULT 0,
                    session_last_error TEXT NOT NULL DEFAULT '',
                    pdf_history TEXT NOT NULL DEFAULT '',
                    si_history TEXT NOT NULL DEFAULT '',
                    publisher_strategy TEXT NOT NULL DEFAULT '',
                    publisher_support TEXT NOT NULL DEFAULT '',
                    publisher_min_test TEXT NOT NULL DEFAULT '',
                    ref_started_at TEXT NOT NULL DEFAULT '',
                    ref_finished_at TEXT NOT NULL DEFAULT '',
                    ref_duration_s TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );
                """
            )
            self._conn.commit()

    def start_run(
        self,
        run_id: str,
        total_refs: int,
        layout: str = "split-si",
        meta: Optional[dict[str, Any]] = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO runs (run_id, project_dir, layout, total_refs, started_at, status, meta_json)
                VALUES (?, ?, ?, ?, ?, 'running', ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    project_dir = excluded.project_dir,
                    layout = excluded.layout,
                    total_refs = excluded.total_refs,
                    started_at = excluded.started_at,
                    status = 'running',
                    meta_json = excluded.meta_json
                """,
                (
                    run_id,
                    str(self.project_dir),
                    layout,
                    int(total_refs),
                    _now_iso(),
                    json.dumps(meta or {}, ensure_ascii=False),
                ),
            )
            self._conn.commit()

    def finish_run(self, run_id: str, status: str = "completed") -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE runs
                SET finished_at = ?, status = ?
                WHERE run_id = ?
                """,
                (_now_iso(), status, run_id),
            )
            self._conn.commit()

    def upsert_ref_result(self, row: dict[str, Any]) -> None:
        ref_id = int(row.get("id") if "id" in row else row["ref_id"])
        si_paths_val = row.get("si_paths_json")
        if si_paths_val is None:
            raw_si = row.get("si_paths", "[]")
            if isinstance(raw_si, list):
                si_paths_val = json.dumps(raw_si, ensure_ascii=False)
            elif isinstance(raw_si, str):
                si_paths_val = raw_si or "[]"
            else:
                si_paths_val = "[]"

        publisher = str(row.get("publisher") or "")
        strat = publisher_strategy(publisher)

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO ref_results (
                    ref_id, doi, label, publisher,
                    pdf_status, si_status, main_path, si_paths_json,
                    oa_source, backend_used, retry_count,
                    session_restarts, session_last_error,
                    pdf_history, si_history,
                    publisher_strategy, publisher_support, publisher_min_test,
                    ref_started_at, ref_finished_at, ref_duration_s, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ref_id) DO UPDATE SET
                    doi = excluded.doi,
                    label = excluded.label,
                    publisher = excluded.publisher,
                    pdf_status = excluded.pdf_status,
                    si_status = excluded.si_status,
                    main_path = excluded.main_path,
                    si_paths_json = excluded.si_paths_json,
                    oa_source = excluded.oa_source,
                    backend_used = excluded.backend_used,
                    retry_count = excluded.retry_count,
                    session_restarts = excluded.session_restarts,
                    session_last_error = excluded.session_last_error,
                    pdf_history = excluded.pdf_history,
                    si_history = excluded.si_history,
                    publisher_strategy = excluded.publisher_strategy,
                    publisher_support = excluded.publisher_support,
                    publisher_min_test = excluded.publisher_min_test,
                    ref_started_at = excluded.ref_started_at,
                    ref_finished_at = excluded.ref_finished_at,
                    ref_duration_s = excluded.ref_duration_s,
                    updated_at = excluded.updated_at
                """,
                (
                    ref_id,
                    str(row.get("doi") or ""),
                    str(row.get("label") or ""),
                    publisher,
                    str(row.get("pdf_status") or ""),
                    str(row.get("si_status") or ""),
                    str(row.get("main_path") or ""),
                    si_paths_val,
                    str(row.get("oa_source") or ""),
                    str(row.get("backend_used") or ""),
                    int(row.get("retry_count") or 0),
                    int(row.get("session_restarts") or 0),
                    str(row.get("session_last_error") or ""),
                    str(row.get("pdf_history") or ""),
                    str(row.get("si_history") or ""),
                    str(row.get("publisher_strategy") or strat["family"]),
                    str(row.get("publisher_support") or strat["support"]),
                    str(row.get("publisher_min_test") or strat["min_test"]),
                    str(row.get("ref_started_at") or ""),
                    str(row.get("ref_finished_at") or ""),
                    str(row.get("ref_duration_s") or ""),
                    _now_iso(),
                ),
            )
            self._conn.commit()

    def get_ref_result(self, ref_id: int) -> Optional[dict[str, Any]]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT * FROM ref_results WHERE ref_id = ?",
                (int(ref_id),),
            )
            row = cur.fetchone()
            return dict(row) if row is not None else None

    def get_all_ref_results(self) -> list[dict[str, Any]]:
        with self._lock:
            cur = self._conn.execute("SELECT * FROM ref_results ORDER BY ref_id ASC")
            return [dict(r) for r in cur.fetchall()]

    def as_report_rows(self) -> list[dict[str, Any]]:
        """Convert stored ``ref_results`` rows to deterministic report dicts sorted by ``id``."""
        rows: list[dict[str, Any]] = []
        for rec in self.get_all_ref_results():
            rows.append(
                {
                    "id": rec["ref_id"],
                    "label": rec["label"],
                    "doi": rec["doi"],
                    "publisher": rec["publisher"],
                    "pdf_status": rec["pdf_status"],
                    "si_status": rec["si_status"],
                    "main_path": rec["main_path"],
                    "si_paths": rec["si_paths_json"],
                    "oa_source": rec["oa_source"],
                    "backend_used": rec["backend_used"],
                    "ref_started_at": rec["ref_started_at"],
                    "ref_finished_at": rec["ref_finished_at"],
                    "ref_duration_s": rec["ref_duration_s"],
                    "pdf_history": rec["pdf_history"],
                    "si_history": rec["si_history"],
                    "retry_count": rec["retry_count"],
                    "session_restarts": rec["session_restarts"],
                    "session_last_error": rec["session_last_error"],
                    "publisher_strategy": rec["publisher_strategy"],
                    "publisher_support": rec["publisher_support"],
                    "publisher_min_test": rec["publisher_min_test"],
                }
            )
        rows.sort(key=lambda r: int(r["id"]))
        return rows

    def sync_report_with_existing_files(
        self,
        report: Optional[list[dict[str, Any]]] = None,
        *,
        layout: str = "split-si",
        max_id: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        rows = report if report is not None else self.as_report_rows()
        return sync_report_with_existing_files(
            rows,
            self.project_dir,
            layout=layout,
            max_id=max_id,
            store=self,
        )

    def write_report_csv(
        self,
        report: Optional[list[dict[str, Any]]] = None,
        report_path: Optional[Path] = None,
        *,
        run_dir: Optional[Path] = None,
    ) -> Path:
        """Write deterministic ``ref_id``-sorted ``download_report.csv`` atomically."""
        with self._csv_lock:
            rows = list(report) if report is not None else self.as_report_rows()
            rows.sort(key=lambda r: int(r.get("id") if "id" in r else r["ref_id"]))

            target = Path(report_path) if report_path is not None else (self.project_dir / "download_report.csv")
            target.parent.mkdir(parents=True, exist_ok=True)

            # Build unified fieldnames preserving canonical order plus any extra keys
            extra_keys: list[str] = []
            known = set(REPORT_FIELDNAMES)
            for row in rows:
                for k in row.keys():
                    if k not in known and not k.startswith("_") and k not in extra_keys:
                        extra_keys.append(k)
            fieldnames = REPORT_FIELDNAMES + extra_keys

            tid = threading.get_ident()
            tmp = target.with_name(f".{target.name}.tmp.{os.getpid()}.{tid}")
            try:
                with open(tmp, "w", newline="", encoding="utf-8") as f:
                    writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
                    writer.writeheader()
                    for row in rows:
                        clean_row = {k: row.get(k, "") for k in fieldnames}
                        if "id" not in row and "ref_id" in row:
                            clean_row["id"] = row["ref_id"]
                        if not clean_row.get("si_paths") and "si_paths_json" in row:
                            clean_row["si_paths"] = row["si_paths_json"]
                        writer.writerow(clean_row)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, target)
            except Exception:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
                raise

            if run_dir is not None:
                run_copy = Path(run_dir) / target.name
                run_copy.parent.mkdir(parents=True, exist_ok=True)
                run_tmp = run_copy.with_name(f".{run_copy.name}.tmp.{os.getpid()}.{tid}")
                try:
                    shutil.copy2(target, run_tmp)
                    os.replace(run_tmp, run_copy)
                finally:
                    if run_tmp.exists():
                        try:
                            run_tmp.unlink()
                        except OSError:
                            pass

            return target

    def close(self) -> None:
        with self._lock:
            self._conn.close()


__all__ = [
    "REPORT_FIELDNAMES",
    "RunStore",
    "SI_ASSET_EXTENSIONS",
    "STATUS_ALREADY_EXISTS",
    "STATUS_DOWNLOADED",
    "STATUS_FAILED",
    "STATUS_IGNORED",
    "STATUS_MANUAL",
    "STATUS_MANUAL_RESOLVED",
    "STATUS_NOT_FOUND",
    "append_history_text",
    "atomic_write_bytes",
    "atomic_write_text",
    "candidate_main_pdf_paths",
    "cleanup_part_file",
    "finalize_part_file",
    "find_existing_main_pdf",
    "find_existing_si_asset",
    "find_existing_si_assets",
    "part_path_for",
    "ref_output_paths",
    "sync_report_with_existing_files",
]
