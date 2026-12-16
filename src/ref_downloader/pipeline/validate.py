"""Multi-registry DOI validation and metadata enrichment pipeline."""

from __future__ import annotations

import html as html_lib
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

from ref_downloader.config import Config, load_config, user_agent_from
from ref_downloader.models import (
    DOI_RE,
    RefRecord,
    canonicalize_doi_input,
    extract_year,
    make_label,
    normalize_doi,
)
from ref_downloader.network import make_httpx_client
from ref_downloader.publishers.registry import (
    CROSSREF_MEMBER_MAP,
    JOURNAL_PUBLISHER_MAP,
    JOURNAL_SHORT,
    PUBLISHER_MAP,
    detect_platform,
    detect_publisher,
    publisher_strategy,
    shorten_journal,
)

CROSSREF_API_BASE = "https://api.crossref.org/works"
OPENALEX_API_BASE = "https://api.openalex.org/works"
DATACITE_API_BASE = "https://api.datacite.org/dois"
DOI_RESOLVER_BASE = "https://doi.org"


_JATS_TAG_RE = re.compile(r"</?(?:jats:|mml:)?[a-zA-Z][a-zA-Z0-9:_-]*(?:\s+[^<>]*?)?/?>")
_NEWLINE_BEFORE_SUBSUP_RE = re.compile(r"(?<=\S)\s*[\r\n]+\s*(?=<(?:jats:)?(?:sub|sup|inf)\b)", re.IGNORECASE)


def clean_metadata_text(raw: Any) -> str:
    """Clean Crossref/OpenAlex/DataCite title & journal text: strip JATS/HTML inline tags, unescape HTML entities, collapse whitespace."""
    if raw is None:
        return ""
    text = str(raw)
    if not text:
        return ""
    text = _NEWLINE_BEFORE_SUBSUP_RE.sub("", text)
    text = _JATS_TAG_RE.sub("", text)
    text = html_lib.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _parse_author_name_str(name: str) -> dict[str, str]:
    raw = (name or "").strip()
    if not raw:
        return {"family": "", "given": ""}
    if "," in raw:
        fam, giv = [p.strip() for p in raw.split(",", 1)]
        return {"family": fam, "given": giv}
    parts = raw.split()
    if len(parts) == 1:
        return {"family": parts[0], "given": ""}
    return {"family": parts[-1], "given": " ".join(parts[:-1])}


def _normalize_crossref_msg(msg: dict[str, Any]) -> dict[str, Any]:
    raw_titles = msg.get("title") or [""]
    title = raw_titles[0] if isinstance(raw_titles, list) and raw_titles else str(raw_titles or "")
    raw_journal = msg.get("container-title") or [""]
    journal = raw_journal[0] if isinstance(raw_journal, list) and raw_journal else str(raw_journal or "")

    authors_list: list[dict[str, str]] = []
    for a in msg.get("author") or []:
        if not isinstance(a, dict):
            continue
        fam = str(a.get("family") or a.get("name") or "").strip()
        giv = str(a.get("given") or "").strip()
        if fam or giv:
            authors_list.append({"family": fam, "given": giv})

    tdm_urls: list[str] = []
    for lk in msg.get("link") or []:
        if not isinstance(lk, dict):
            continue
        url = str(lk.get("URL") or "").strip()
        ctype = str(lk.get("content-type") or "").lower()
        if url and ("pdf" in ctype or ctype == "unspecified" or url.lower().endswith(".pdf")):
            if url not in tdm_urls:
                tdm_urls.append(url)

    member_val = msg.get("member")
    member_id = str(member_val).strip() if member_val is not None and str(member_val).strip() else None

    return {
        "source_registry": "crossref",
        "title": clean_metadata_text(title),
        "authors_list": authors_list,
        "year": extract_year(msg),
        "journal": clean_metadata_text(journal),
        "member_id": member_id,
        "volume": str(msg.get("volume") or ""),
        "issue": str(msg.get("issue") or ""),
        "pages": str(msg.get("page") or ""),
        "oa_pdf_url": None,
        "oa_source": None,
        "oa_version": None,
        "pmcid": None,
        "crossref_tdm_urls": tdm_urls,
    }


def _normalize_openalex_work(work: dict[str, Any]) -> dict[str, Any]:
    authors_list: list[dict[str, str]] = []
    for au in work.get("authorships") or []:
        if not isinstance(au, dict):
            continue
        author_obj = au.get("author") or {}
        disp = str(author_obj.get("display_name") or au.get("raw_author_name") or "").strip()
        if disp:
            authors_list.append(_parse_author_name_str(disp))

    loc = work.get("primary_location") or {}
    src = (loc.get("source") or {}) if isinstance(loc, dict) else {}
    journal = str(src.get("display_name") or "")
    biblio = work.get("biblio") or {}
    fp = str(biblio.get("first_page") or "")
    lp = str(biblio.get("last_page") or "")
    pages = f"{fp}-{lp}" if (fp and lp and fp != lp) else fp

    best_oa = work.get("best_oa_location") or {}
    oa_block = work.get("open_access") or {}
    oa_pdf_url = best_oa.get("pdf_url") or None
    oa_version = best_oa.get("version") or None
    oa_source = "openalex" if oa_pdf_url else None
    if not oa_pdf_url and oa_block.get("is_oa") and oa_block.get("oa_url"):
        cand = str(oa_block["oa_url"])
        if cand.lower().endswith(".pdf") or "/pdf" in cand.lower():
            oa_pdf_url = cand
            oa_source = "openalex"

    ids = work.get("ids") or {}
    pmcid_raw = str(ids.get("pmcid") or "").strip()
    pmcid = pmcid_raw.rstrip("/").split("/")[-1] if pmcid_raw else None

    return {
        "source_registry": "openalex",
        "title": clean_metadata_text(work.get("title") or ""),
        "authors_list": authors_list,
        "year": int(work.get("publication_year") or 0),
        "journal": clean_metadata_text(journal),
        "member_id": None,
        "volume": str(biblio.get("volume") or ""),
        "issue": str(biblio.get("issue") or ""),
        "pages": pages,
        "oa_pdf_url": oa_pdf_url,
        "oa_source": oa_source,
        "oa_version": oa_version,
        "pmcid": pmcid,
        "crossref_tdm_urls": [],
    }


def _normalize_datacite_record(payload: dict[str, Any]) -> dict[str, Any]:
    data = payload.get("data") or payload
    attrs = data.get("attributes") if isinstance(data, dict) else None
    if not isinstance(attrs, dict):
        attrs = data if isinstance(data, dict) else {}

    titles = attrs.get("titles") or []
    title = ""
    if isinstance(titles, list) and titles:
        first_t = titles[0]
        title = str(first_t.get("title") or "") if isinstance(first_t, dict) else str(first_t)
    elif attrs.get("title"):
        title = str(attrs.get("title"))

    authors_list: list[dict[str, str]] = []
    for c in attrs.get("creators") or []:
        if not isinstance(c, dict):
            continue
        fam = str(c.get("familyName") or "").strip()
        giv = str(c.get("givenName") or "").strip()
        if not fam and c.get("name"):
            parsed = _parse_author_name_str(str(c["name"]))
            fam, giv = parsed["family"], parsed["given"]
        if fam or giv:
            authors_list.append({"family": fam, "given": giv})

    container = attrs.get("container") or {}
    journal = ""
    if isinstance(container, dict):
        journal = str(container.get("title") or "")
    if not journal:
        journal = str(attrs.get("publisher") or "")

    fp = str(container.get("firstPage") or "") if isinstance(container, dict) else ""
    lp = str(container.get("lastPage") or "") if isinstance(container, dict) else ""
    pages = f"{fp}-{lp}" if (fp and lp and fp != lp) else fp

    return {
        "source_registry": "datacite",
        "title": clean_metadata_text(title),
        "authors_list": authors_list,
        "year": int(attrs.get("publicationYear") or 0),
        "journal": clean_metadata_text(journal),
        "member_id": None,
        "volume": str(container.get("volume") or "") if isinstance(container, dict) else "",
        "issue": str(container.get("issue") or "") if isinstance(container, dict) else "",
        "pages": pages,
        "oa_pdf_url": None,
        "oa_source": None,
        "oa_version": None,
        "pmcid": None,
        "crossref_tdm_urls": [],
    }


def _normalize_csl_json(csl: dict[str, Any]) -> dict[str, Any]:
    title_raw = csl.get("title") or ""
    title = title_raw[0] if isinstance(title_raw, list) and title_raw else str(title_raw)
    journal_raw = csl.get("container-title") or csl.get("publisher") or ""
    journal = journal_raw[0] if isinstance(journal_raw, list) and journal_raw else str(journal_raw)

    authors_list: list[dict[str, str]] = []
    for a in csl.get("author") or []:
        if not isinstance(a, dict):
            continue
        fam = str(a.get("family") or a.get("literal") or "").strip()
        giv = str(a.get("given") or "").strip()
        if fam or giv:
            authors_list.append({"family": fam, "given": giv})

    return {
        "source_registry": "csl_json",
        "title": clean_metadata_text(title),
        "authors_list": authors_list,
        "year": extract_year(csl),
        "journal": clean_metadata_text(journal),
        "member_id": None,
        "volume": str(csl.get("volume") or ""),
        "issue": str(csl.get("issue") or ""),
        "pages": str(csl.get("page") or ""),
        "oa_pdf_url": None,
        "oa_source": None,
        "oa_version": None,
        "pmcid": None,
        "crossref_tdm_urls": [],
    }


def _fetch_crossref_raw(doi: str, cfg: Config, ua: str) -> dict[str, Any]:
    url = f"{CROSSREF_API_BASE}/{quote(doi, safe='')}"
    try:
        with make_httpx_client(url, cfg, headers={"User-Agent": ua}) as client:
            resp = client.get(url)
            if resp.status_code != 200:
                return {}
            return resp.json().get("message", {}) or {}
    except Exception:
        return {}


def _fetch_openalex_raw(doi: str, cfg: Config, ua: str) -> dict[str, Any]:
    url = f"{OPENALEX_API_BASE}/https://doi.org/{quote(doi, safe='/')}"
    try:
        with make_httpx_client(url, cfg, headers={"User-Agent": ua}) as client:
            resp = client.get(url)
            if resp.status_code != 200:
                return {}
            return resp.json() or {}
    except Exception:
        return {}


def _fetch_datacite_raw(doi: str, cfg: Config, ua: str) -> dict[str, Any]:
    url = f"{DATACITE_API_BASE}/{quote(doi, safe='/')}"
    try:
        with make_httpx_client(url, cfg, headers={"User-Agent": ua}) as client:
            resp = client.get(url)
            if resp.status_code != 200:
                return {}
            return resp.json() or {}
    except Exception:
        return {}


def _fetch_csl_raw(doi: str, cfg: Config, ua: str) -> dict[str, Any]:
    url = f"{DOI_RESOLVER_BASE}/{quote(doi, safe='/')}"
    try:
        with make_httpx_client(
            url,
            cfg,
            headers={"User-Agent": ua, "Accept": "application/vnd.citationstyles.csl+json"},
        ) as client:
            resp = client.get(url)
            if resp.status_code != 200:
                return {}
            data = resp.json()
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_ARXIV_VERSION_RE = re.compile(r"^(10\.48550/arxiv\.[^/\s]+?)v\d+$", re.IGNORECASE)


def _lookup_registries_once(clean_doi: str, eff_cfg: Config, ua: str) -> dict[str, Any]:
    # 1. Crossref
    cr = _fetch_crossref_raw(clean_doi, eff_cfg, ua)
    if cr:
        return _normalize_crossref_msg(cr)

    # 2. OpenAlex
    oa = _fetch_openalex_raw(clean_doi, eff_cfg, ua)
    if oa and (oa.get("title") or oa.get("id")):
        return _normalize_openalex_work(oa)

    # 3. DataCite (arXiv 10.48550, Zenodo 10.5281, datasets)
    dc = _fetch_datacite_raw(clean_doi, eff_cfg, ua)
    if dc and dc.get("data"):
        return _normalize_datacite_record(dc)

    # 4. Content-negotiated doi.org CSL-JSON (JaLC 10.1246/10.5796, Chinese DOIs 10.1360/10.6023/10.3866)
    csl = _fetch_csl_raw(clean_doi, eff_cfg, ua)
    if csl and (csl.get("title") or csl.get("DOI") or csl.get("container-title")):
        return _normalize_csl_json(csl)

    return {}


def fetch_metadata(
    doi: str,
    user_agent: Optional[str] = None,
    *,
    cfg: Optional[Config] = None,
) -> dict[str, Any]:
    """Multi-registry DOI lookup: Crossref -> OpenAlex -> DataCite -> doi.org CSL-JSON."""
    eff_cfg = cfg or load_config()
    ua = user_agent or user_agent_from(eff_cfg)
    clean_doi = canonicalize_doi_input(doi)
    if not clean_doi or not DOI_RE.match(clean_doi):
        return {}

    meta = _lookup_registries_once(clean_doi, eff_cfg, ua)
    if meta:
        return meta

    # DataCite registers arXiv DOIs without version suffix (10.48550/arXiv.YYMM.NNNNN)
    m_ver = _ARXIV_VERSION_RE.match(clean_doi)
    if m_ver:
        return _lookup_registries_once(m_ver.group(1), eff_cfg, ua)

    return {}


def _coerce_normalized_meta(raw: dict[str, Any]) -> dict[str, Any]:
    """Accept either an already-normalized metadata dict or a raw Crossref message dict."""
    if "source_registry" in raw or "authors_list" in raw:
        return raw
    if "data" in raw and isinstance(raw.get("data"), dict) and "attributes" in raw["data"]:
        return _normalize_datacite_record(raw)
    if "authorships" in raw or "publication_year" in raw:
        return _normalize_openalex_work(raw)
    return _normalize_crossref_msg(raw)


def validate_one(
    ref: dict[str, Any],
    user_agent: Optional[str] = None,
    *,
    cfg: Optional[Config] = None,
) -> dict[str, Any]:
    """Validate and enrich a single reference dict via multi-registry cascade."""
    ref_id = int(ref["id"])
    raw_doi = ref.get("doi")
    doi = canonicalize_doi_input(str(raw_doi)).lower() if raw_doi else None
    if doi and not DOI_RE.match(doi):
        doi = None

    if not doi:
        rec = RefRecord(
            id=ref_id,
            doi=None,
            status="no_doi",
            label=f"Ref{ref_id:02d}_NoDOI",
            title=str(ref.get("unstructured") or ref.get("title") or "")[:200],
            authors=str(ref.get("author") or ""),
            authors_list=[],
            year=0,
            journal="",
            publisher="unknown",
            error="No DOI available in reference data",
        )
        return rec.to_dict()

    raw_meta = fetch_metadata(doi, user_agent, cfg=cfg)
    if not raw_meta:
        rec = RefRecord(
            id=ref_id,
            doi=doi,
            status="failed",
            label=f"Ref{ref_id:02d}_UnverifiedDOI",
            publisher=detect_publisher(doi),
            error=f"DOI not found in Crossref/OpenAlex/DataCite/doi.org: {doi}",
        )
        return rec.to_dict()

    meta = _coerce_normalized_meta(raw_meta)
    authors_list: list[dict[str, str]] = list(meta.get("authors_list") or [])
    first_author = authors_list[0].get("family", "Unknown") if authors_list else "Unknown"
    if not first_author and authors_list and authors_list[0].get("given"):
        first_author = authors_list[0]["given"]
    all_authors = ", ".join(
        f"{a.get('family', '')} {a.get('given', '')}".strip()
        for a in authors_list
        if (a.get("family") or a.get("given"))
    )

    year = int(meta.get("year") or 0)
    journal = str(meta.get("journal") or "")
    member_id = meta.get("member_id")
    publisher = detect_publisher(doi, journal, member_id=member_id)
    label = make_label(first_author, year, journal)

    rec = RefRecord(
        id=ref_id,
        doi=doi,
        status="verified",
        label=label,
        title=str(meta.get("title") or ""),
        authors=all_authors,
        authors_list=authors_list,
        year=year,
        journal=journal,
        publisher=publisher,
        member_id=member_id,
        volume=str(meta.get("volume") or ""),
        issue=str(meta.get("issue") or ""),
        pages=str(meta.get("pages") or ""),
        oa_pdf_url=meta.get("oa_pdf_url") or None,
        oa_source=meta.get("oa_source") or None,
        oa_version=meta.get("oa_version") or None,
        pmcid=meta.get("pmcid") or None,
        crossref_tdm_urls=list(meta.get("crossref_tdm_urls") or []),
        error="",
    )
    return rec.to_dict()


def validate_references(
    raw_data: dict[str, Any],
    *,
    cfg: Optional[Config] = None,
    existing_validated: Optional[dict[str, Any]] = None,
    enrich_oa: bool = True,
    rate_limit_delay: float = 0.15,
) -> dict[str, Any]:
    """Validate all references in *raw_data* incrementally and optionally enrich OA URLs."""
    eff_cfg = cfg or load_config()
    ua = user_agent_from(eff_cfg)

    existing_by_id: dict[int, dict[str, Any]] = {}
    if existing_validated:
        for r in existing_validated.get("references", []) or []:
            if r.get("status") == "verified":
                existing_by_id[int(r["id"])] = r

    results: list[dict[str, Any]] = []
    verified_new = 0
    skipped = 0
    failed = 0
    no_doi = 0

    for ref in raw_data.get("references", []) or []:
        ref_id = int(ref["id"])
        cached = existing_by_id.get(ref_id)
        if cached is not None:
            ref_doi_norm = normalize_doi(str(ref.get("doi") or ""))
            cached_doi_norm = normalize_doi(str(cached.get("doi") or ""))
            if ref_doi_norm and cached_doi_norm and ref_doi_norm == cached_doi_norm:
                cleaned_cached = dict(cached)
                if cleaned_cached.get("title"):
                    cleaned_cached["title"] = clean_metadata_text(cleaned_cached["title"])
                if cleaned_cached.get("journal"):
                    cleaned_cached["journal"] = clean_metadata_text(cleaned_cached["journal"])
                results.append(cleaned_cached)
                skipped += 1
                continue

        res = validate_one(ref, ua, cfg=eff_cfg)
        results.append(res)
        st = res.get("status")
        if st == "verified":
            verified_new += 1
        elif st == "no_doi":
            no_doi += 1
        else:
            failed += 1

        if rate_limit_delay > 0:
            time.sleep(rate_limit_delay)

    results.sort(key=lambda r: int(r["id"]))

    if enrich_oa and eff_cfg.oa.enabled:
        from ref_downloader.pipeline.oa_fast_lane import enrich_oa_metadata

        enrich_oa_metadata(results, cfg=eff_cfg)

    total_verified = verified_new + skipped
    return {
        "parent_doi": raw_data.get("parent_doi", ""),
        "parent_title": clean_metadata_text(raw_data.get("parent_title", "")),
        "validated_at": datetime.now().isoformat(timespec="seconds"),
        "summary": {
            "total": len(results),
            "verified": total_verified,
            "failed": failed,
            "no_doi": no_doi,
        },
        "references": results,
    }


def resolve_input(arg: str) -> tuple[Path, Path, Path]:
    """Resolve validate CLI argument to ``(project_dir, raw_json_path, validated_json_path)``."""
    p = Path(arg).expanduser()
    if p.suffix == ".json" and p.exists():
        project_dir = p.parent
        return project_dir, p, project_dir / "refs_validated.json"
    if p.is_dir() and (p / "refs_raw.json").exists():
        return p, p / "refs_raw.json", p / "refs_validated.json"
    # Fallback: match default `refdl extract` nested dir `<target>_refs/<target>/`
    nested = p.parent / f"{p.name}_refs" / p.name
    if nested.is_dir() and (nested / "refs_raw.json").exists():
        return nested, nested / "refs_raw.json", nested / "refs_validated.json"
    raise FileNotFoundError(f"Cannot find refs_raw.json in '{arg}'")


__all__ = [
    "CROSSREF_MEMBER_MAP",
    "JOURNAL_PUBLISHER_MAP",
    "JOURNAL_SHORT",
    "PUBLISHER_MAP",
    "clean_metadata_text",
    "detect_platform",
    "detect_publisher",
    "extract_year",
    "fetch_metadata",
    "make_label",
    "publisher_strategy",
    "resolve_input",
    "shorten_journal",
    "validate_one",
    "validate_references",
]
