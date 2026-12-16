"""Core data models, runtime context, circuit breaker, and canonical DOI/label helpers."""

from __future__ import annotations

import asyncio
import contextvars
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal, Optional
from urllib.parse import unquote

from ref_downloader.publishers.registry import shorten_journal

DOI_RE = re.compile(r"^10\.\d+/[^\s]+$", re.IGNORECASE)
# Match standard DOIs and legacy SICI DOIs containing `<page::AID-XXX>` while
# excluding URL query (`?`) / fragment (`#`) suffixes and HTML tags (`<br>`, `</a>`).
DOI_SEARCH_RE = re.compile(
    r"10\.\d{4,9}/(?:<[^\s<>]*:[^\s<>]*>|[^\s\"<>?#])+",
    re.IGNORECASE,
)
_DOI_URL_PREFIX_RE = re.compile(r"^https?://(?:dx\.)?doi\.org/", re.IGNORECASE)
_DOI_SCHEME_RE = re.compile(r"^doi:\s*", re.IGNORECASE)
_INVISIBLE_CHARS_RE = re.compile(r"[\u200b-\u200d\u2060\ufeff]")

# Process-local ContextVar holding the active reference dict/record for structured logging
current_ref: contextvars.ContextVar[Optional[dict[str, Any]]] = contextvars.ContextVar(
    "current_ref",
    default=None,
)


_PCT_ESCAPE_RE = re.compile(r"%[0-9a-fA-F]{2}")


def _strip_outer_doi_noise(text: str) -> str:
    """Iteratively strip whitespace, paired wrappers, and trailing/leading punctuation."""
    wrappers = (("{", "}"), ("<", ">"), ("(", ")"), ("[", "]"), ('"', '"'), ("'", "'"))
    unpaired_pairs = (("(", ")"), ("[", "]"), ("{", "}"), ("<", ">"))

    prev = None
    while text != prev:
        prev = text
        text = text.strip()
        # Strip trailing/leading sentence punctuation and quotes
        text = text.rstrip(".,;'\"").lstrip(".,;'\"")
        text = text.strip()
        # Strip paired wrappers
        for left, right in wrappers:
            if len(text) >= 2 and text.startswith(left) and text.endswith(right):
                text = text[1:-1].strip()
        # Strip unmatched trailing closing brackets (e.g., "(see 10.1021/foo)")
        for left, right in unpaired_pairs:
            if text.endswith(right) and text.count(right) > text.count(left):
                text = text[:-1].strip()
            if text.startswith(left) and text.count(left) > text.count(right):
                text = text[1:].strip()
    return text


def canonicalize_doi_input(raw: str) -> str:
    """Step-0 DOI canonicalization (preserves case of suffix unless normalized).

    Handles full-width punctuation, wrapping brackets/quotes, ``doi:`` prefix,
    ``https://doi.org/`` / ``http://dx.doi.org/`` URLs, URL-encoded slashes, and
    trailing sentence punctuation.
    """
    text = (raw or "").strip()
    if not text:
        return ""

    # Strip invisible zero-width / BOM chars and normalize non-breaking spaces + CJK full-width
    text = _INVISIBLE_CHARS_RE.sub("", text).replace("\u00a0", " ")
    text = text.replace("／", "/").replace("：", ":").replace("．", ".")

    was_url = bool(re.search(r"https?://", text, re.IGNORECASE))
    prev = None
    while text != prev:
        prev = text
        text = _strip_outer_doi_noise(text)
        if _DOI_SCHEME_RE.match(text):
            text = _DOI_SCHEME_RE.sub("", text, count=1).strip()
        if _DOI_URL_PREFIX_RE.match(text):
            was_url = True
            text = _DOI_URL_PREFIX_RE.sub("", text, count=1).strip()
        if _PCT_ESCAPE_RE.search(text):
            text = unquote(text)
        # Strip URL query/fragment suffixes (e.g. ?via=ihub, ?ref=article_openPDF, #tab-1)
        if was_url and ("?" in text or "#" in text):
            text = re.split(r"[?#]", text, maxsplit=1)[0].strip()
        elif re.search(r"(?:\?[A-Za-z0-9_.-]+=|#[A-Za-z0-9_.-]+$)", text):
            text = re.split(r"(?:\?[A-Za-z0-9_.-]+=|#[A-Za-z0-9_.-]+$)", text, maxsplit=1)[0].strip()
        text = _strip_outer_doi_noise(text)

    return text.strip()


def normalize_doi(raw: str) -> str:
    """Canonicalize and lowercase a DOI for comparison and deduplication."""
    return canonicalize_doi_input(raw).lower()


def looks_like_doi(value: str) -> bool:
    """Return True if *value* canonicalizes to a syntactically valid DOI."""
    canonical = canonicalize_doi_input(value)
    return bool(canonical and DOI_RE.match(canonical))


def doi_to_project_name(doi: str) -> str:
    """Convert DOI to a filesystem-safe project directory name using the suffix after '/'."""
    canonical = canonicalize_doi_input(doi) or (doi or "").strip()
    suffix = canonical.split("/")[-1]
    cleaned = re.sub(r'[<>:"/\\|?*]+', "_", suffix).strip(" .")
    return cleaned or "unnamed_project"


def sanitize_filename_part(text: str, *, max_len: int = 80) -> str:
    """Sanitize a string component for safe cross-platform filenames."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", (text or "").strip())
    cleaned = re.sub(r"\s+", "", cleaned).strip(" ._")
    if max_len > 0:
        cleaned = cleaned[:max_len]
    return cleaned


def extract_year(msg: dict[str, Any]) -> int:
    """Extract publication year from Crossref, OpenAlex, or DataCite metadata dicts."""
    if not isinstance(msg, dict):
        return 0
    for key in ("published-print", "published-online", "published", "issued", "created"):
        dp = msg.get(key)
        if isinstance(dp, dict) and "date-parts" in dp:
            parts = dp["date-parts"]
            if isinstance(parts, list) and parts and isinstance(parts[0], list) and parts[0]:
                try:
                    year = int(parts[0][0])
                    if 1800 <= year <= 2100:
                        return year
                except (TypeError, ValueError):
                    pass

    for flat_key in ("publication_year", "publicationYear", "year"):
        val = msg.get(flat_key)
        if val is not None and str(val).strip().isdigit():
            year = int(str(val).strip())
            if 1800 <= year <= 2100:
                return year
    return 0


def make_label(first_author: str, year: int, journal: str) -> str:
    """Generate a deterministic short label like ``Lee2016_NatEnergy``."""
    author = (first_author or "").strip().split(",")[0].split(" ")[-1]
    author = author.replace("-", "").replace("'", "")
    author = sanitize_filename_part(author, max_len=40)
    if not author or author == "?":
        author = "Unknown"
    j_short = shorten_journal(journal)
    return f"{author}{year}_{j_short}"


def build_output_stem(ref_id: int, label: str, max_id: int = 99) -> str:
    """Build zero-padded filename stem (minimum 2 digits, expanding for >=100 refs)."""
    pad = max(2, len(str(max(1, int(max_id)))))
    safe_label = sanitize_filename_part(label, max_len=120) or f"Ref{int(ref_id):0{pad}d}"
    return f"{int(ref_id):0{pad}d}_{safe_label}"


@dataclass
class RefRecord:
    """Normalized reference record persisted in refs_raw.json / refs_validated.json."""

    id: int
    doi: Optional[str] = None
    status: str = "pending"  # verified | failed | no_doi | pending
    label: str = ""
    title: str = ""
    authors: str = ""
    authors_list: list[dict[str, str]] = field(default_factory=list)
    year: int = 0
    journal: str = ""
    publisher: str = "unknown"
    member_id: Optional[str] = None
    volume: str = ""
    issue: str = ""
    pages: str = ""
    oa_pdf_url: Optional[str] = None
    oa_source: Optional[str] = None
    oa_version: Optional[str] = None
    pmcid: Optional[str] = None
    crossref_tdm_urls: list[str] = field(default_factory=list)
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RefRecord:
        raw_authors_list = data.get("authors_list")
        authors_list: list[dict[str, str]] = []
        if isinstance(raw_authors_list, list):
            for entry in raw_authors_list:
                if isinstance(entry, dict):
                    authors_list.append(
                        {
                            "family": str(entry.get("family", "")),
                            "given": str(entry.get("given", "")),
                        }
                    )
        raw_tdm = data.get("crossref_tdm_urls")
        tdm_urls = [str(u) for u in raw_tdm] if isinstance(raw_tdm, list) else []
        try:
            year = int(data.get("year") or 0)
        except (TypeError, ValueError):
            year = 0
        return cls(
            id=int(data["id"]),
            doi=data.get("doi") or None,
            status=str(data.get("status") or "pending"),
            label=str(data.get("label") or ""),
            title=str(data.get("title") or ""),
            authors=str(data.get("authors") or ""),
            authors_list=authors_list,
            year=year,
            journal=str(data.get("journal") or ""),
            publisher=str(data.get("publisher") or "unknown"),
            member_id=str(data["member_id"]) if data.get("member_id") is not None else None,
            volume=str(data.get("volume") or ""),
            issue=str(data.get("issue") or ""),
            pages=str(data.get("pages") or ""),
            oa_pdf_url=data.get("oa_pdf_url") or None,
            oa_source=data.get("oa_source") or None,
            oa_version=data.get("oa_version") or None,
            pmcid=data.get("pmcid") or None,
            crossref_tdm_urls=tdm_urls,
            error=str(data.get("error") or ""),
        )


@dataclass
class RunConfig:
    """Execution options and filters for a download run."""

    layout: Literal["split-si", "per-paper", "flat"] = "split-si"
    auto_mode: bool = False
    fail_fast: bool = False
    dry_run: bool = False
    oa_only: bool = False
    main_only: bool = False
    si_only: bool = False
    only_ids: Optional[set[int]] = None
    year_range: Optional[tuple[int, int]] = None
    publishers: Optional[set[str]] = None
    zotero_dedup: Literal["none", "skip", "si-only", "link", "copy"] = "none"
    browser_backend: Literal["auto", "edge", "cloak"] = "auto"
    download_si: bool = True

    def matches_ref(self, ref: dict[str, Any] | RefRecord) -> bool:
        """Return True if *ref* passes id, year, and publisher filters."""
        ref_id = int(ref.id if isinstance(ref, RefRecord) else ref.get("id") or 0)
        year = int(ref.year if isinstance(ref, RefRecord) else (ref.get("year") or 0))
        pub = str(ref.publisher if isinstance(ref, RefRecord) else (ref.get("publisher") or "")).lower()

        if self.only_ids is not None and ref_id not in self.only_ids:
            return False
        if self.year_range is not None:
            lo, hi = self.year_range
            if year <= 0 or year < lo or year > hi:
                return False
        if self.publishers is not None and pub not in {p.lower() for p in self.publishers}:
            return False
        return True


RunFilter = RunConfig


@dataclass
class PublisherBreaker:
    """Per-publisher circuit breaker tracking consecutive barrier/403/429 trips."""

    publisher: str
    consecutive_failures: int = 0
    threshold: int = 2
    cooldown_seconds: float = 180.0
    cooldown_until: float = 0.0
    tripped_count: int = 0
    last_reason: str = ""

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.cooldown_until = 0.0
        self.last_reason = ""

    def record_failure(self, reason: str = "", now: Optional[float] = None) -> bool:
        """Increment failure count; return True when the breaker trips open."""
        ts = time.monotonic() if now is None else now
        self.consecutive_failures += 1
        self.last_reason = reason
        if self.consecutive_failures >= self.threshold:
            self.cooldown_until = ts + self.cooldown_seconds
            self.tripped_count += 1
            return True
        return False

    def is_open(self, now: Optional[float] = None) -> bool:
        ts = time.monotonic() if now is None else now
        return ts < self.cooldown_until

    def remaining_cooldown(self, now: Optional[float] = None) -> float:
        ts = time.monotonic() if now is None else now
        return max(0.0, self.cooldown_until - ts)

    def reset(self) -> None:
        self.consecutive_failures = 0
        self.cooldown_until = 0.0
        self.last_reason = ""


@dataclass
class RunContext:
    """Scoped runtime state container for a single pipeline execution."""

    run_dir: Optional[Path] = None
    project_dir: Optional[Path] = None
    config: Any = None
    run_config: RunConfig = field(default_factory=RunConfig)
    event_bus: Any = None
    store: Any = None
    interaction_channel: Any = None
    network_client: Any = None
    manual_pages: list[dict[str, Any]] = field(default_factory=list)
    manual_retry_pages: list[dict[str, Any]] = field(default_factory=list)
    active_main_pages: list[dict[str, Any]] = field(default_factory=list)
    auto_manual_manager: Any = None
    auto_asset_manager: Any = None
    circuit_breakers: dict[str, PublisherBreaker] = field(default_factory=dict)
    elsevier_hot_until: float = 0.0
    elsevier_hot_reason: str = ""
    paused_event: Optional[asyncio.Event] = None
    stop_requested: bool = False
    current_ref_var: contextvars.ContextVar[Optional[dict[str, Any]]] = field(
        default_factory=lambda: current_ref
    )

    def get_breaker(self, publisher: str) -> PublisherBreaker:
        key = (publisher or "unknown").lower()
        if key not in self.circuit_breakers:
            self.circuit_breakers[key] = PublisherBreaker(publisher=key)
        return self.circuit_breakers[key]


__all__ = [
    "DOI_RE",
    "DOI_SEARCH_RE",
    "PublisherBreaker",
    "RefRecord",
    "RunConfig",
    "RunContext",
    "RunFilter",
    "build_output_stem",
    "canonicalize_doi_input",
    "current_ref",
    "doi_to_project_name",
    "extract_year",
    "looks_like_doi",
    "make_label",
    "normalize_doi",
    "sanitize_filename_part",
]
