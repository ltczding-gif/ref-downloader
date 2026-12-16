"""Multi-source reference extraction cascade, unstructured lookup, PDF fallback, and optional GROBID."""

from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

from rapidfuzz import fuzz

from ref_downloader.config import Config, load_config, user_agent_from
from ref_downloader.models import (
    DOI_RE,
    DOI_SEARCH_RE,
    canonicalize_doi_input,
    doi_to_project_name,
    extract_year,
    normalize_doi,
)
from ref_downloader.network import make_httpx_client

CROSSREF_API_BASE = "https://api.crossref.org/works"
OPENALEX_API_BASE = "https://api.openalex.org/works"
S2_API_BASE = "https://api.semanticscholar.org/graph/v1/paper"
OPENCITATIONS_COCI_BASE = "https://opencitations.net/index/coci/api/v1/references"

_LAST_S2_TS: float = 0.0
_ARXIV_IN_TEXT_RE = re.compile(
    r"(?:arxiv:\s*|arxiv\.org/(?:abs|pdf)/)([a-z\-]+/[0-9]{7}|[0-9]{4}\.[0-9]{4,5}(?:v\d+)?)",
    re.IGNORECASE,
)
_REF_HEADING_RE = re.compile(
    r"^\s*(?:\d+\.?\s*)?(?:references|bibliography|literature\s+cited|works\s+cited|notes\s+and\s+references)\s*$",
    re.IGNORECASE,
)
_NUMBERED_REF_START_RE = re.compile(
    r"^\s*(?:\[(\d{1,4})\]|\((\d{1,4})\)|(\d{1,4})[.)])\s+(.+)$"
)
_INLINE_PAREN_REF_SPLIT_RE = re.compile(r"(?<=[.;\s])(?=\(\d{1,4}\)\s+[A-Z])")


def _pace_s2(min_interval: float = 1.05) -> None:
    global _LAST_S2_TS
    now = time.monotonic()
    wait = min_interval - (now - _LAST_S2_TS)
    if wait > 0:
        time.sleep(wait)
    _LAST_S2_TS = time.monotonic()


def _norm_token(text: str) -> str:
    return re.sub(r"[^\w\s]", " ", (text or "").lower()).strip()


def _first_author_family(author_str: str) -> str:
    raw = (author_str or "").strip()
    if not raw:
        return ""
    first = raw.split(";")[0].split(" and ")[0].strip()
    if "," in first:
        return re.sub(r"[^\w]", "", first.split(",")[0].lower())
    parts = first.split()
    return re.sub(r"[^\w]", "", (parts[-1] if parts else "").lower())


def _title_overlap(a: str, b: str) -> float:
    na, nb = _norm_token(a), _norm_token(b)
    if not na or not nb:
        return 0.0
    ta, tb = set(na.split()), set(nb.split())
    jaccard = len(ta & tb) / max(1, len(ta | tb))
    rf = fuzz.token_set_ratio(na, nb) / 100.0
    return max(jaccard, rf * 0.99 if len(ta) >= 4 else jaccard)


def fetch_crossref(
    doi: str,
    user_agent: Optional[str] = None,
    *,
    cfg: Optional[Config] = None,
) -> dict[str, Any]:
    """Fetch metadata for a single DOI from Crossref API."""
    eff_cfg = cfg or load_config()
    ua = user_agent or user_agent_from(eff_cfg)
    clean_doi = canonicalize_doi_input(doi)
    url = f"{CROSSREF_API_BASE}/{quote(clean_doi, safe='')}"
    try:
        with make_httpx_client(url, eff_cfg, headers={"User-Agent": ua}) as client:
            resp = client.get(url)
            if resp.status_code == 404:
                return {}
            resp.raise_for_status()
            return resp.json().get("message", {}) or {}
    except Exception:
        return {}


def _fetch_openalex_work_by_doi(doi: str, cfg: Config, ua: str) -> dict[str, Any]:
    clean_doi = canonicalize_doi_input(doi)
    url = f"{OPENALEX_API_BASE}/https://doi.org/{quote(clean_doi, safe='/')}"
    try:
        with make_httpx_client(url, cfg, headers={"User-Agent": ua}) as client:
            resp = client.get(url)
            if resp.status_code != 200:
                return {}
            return resp.json() or {}
    except Exception:
        return {}


def _batch_resolve_openalex_ids(openalex_ids: list[str], cfg: Config, ua: str) -> list[dict[str, Any]]:
    """Resolve OpenAlex work URLs/IDs in batches of up to 50."""
    short_ids = []
    for oid in openalex_ids:
        s = str(oid or "").strip().rstrip("/").split("/")[-1]
        if s.startswith("W"):
            short_ids.append(s)
    if not short_ids:
        return []

    out: list[dict[str, Any]] = []
    for i in range(0, len(short_ids), 50):
        chunk = short_ids[i : i + 50]
        filt = "|".join(chunk)
        url = f"{OPENALEX_API_BASE}?filter=openalex_id:{filt}&per-page=50"
        try:
            with make_httpx_client(url, cfg, headers={"User-Agent": ua}) as client:
                resp = client.get(url)
                if resp.status_code == 200:
                    out.extend(resp.json().get("results", []) or [])
        except Exception:
            continue
    return out


def _fetch_openalex_references(
    doi: str,
    cfg: Config,
    ua: str,
) -> tuple[str, list[dict[str, Any]]]:
    work = _fetch_openalex_work_by_doi(doi, cfg, ua)
    if not work:
        return "", []
    parent_title = str(work.get("title") or "")
    ref_ids = work.get("referenced_works") or []
    if not ref_ids:
        return parent_title, []

    works = _batch_resolve_openalex_ids(ref_ids, cfg, ua)
    by_id = {str(w.get("id") or "").rstrip("/").split("/")[-1]: w for w in works}
    refs: list[dict[str, Any]] = []
    for raw_id in ref_ids:
        short = str(raw_id).rstrip("/").split("/")[-1]
        w = by_id.get(short, {})
        if not w:
            continue
        ref_doi = canonicalize_doi_input(str(w.get("doi") or "")).lower() or None
        authorships = w.get("authorships") or []
        first_author = ""
        if authorships and isinstance(authorships[0], dict):
            first_author = str((authorships[0].get("author") or {}).get("display_name") or "")
        loc = w.get("primary_location") or {}
        src = (loc.get("source") or {}) if isinstance(loc, dict) else {}
        biblio = w.get("biblio") or {}
        refs.append(
            {
                "doi": ref_doi,
                "key": short,
                "unstructured": str(w.get("title") or ""),
                "title": str(w.get("title") or ""),
                "author": first_author,
                "year": str(w.get("publication_year") or ""),
                "journal": str(src.get("display_name") or ""),
                "volume": str(biblio.get("volume") or ""),
                "first_page": str(biblio.get("first_page") or ""),
                "source": "openalex",
            }
        )
    return parent_title, refs


def _fetch_s2_references(
    doi: str,
    cfg: Config,
    *,
    backoff_429_s: float = 30.0,
) -> list[dict[str, Any]]:
    clean_doi = canonicalize_doi_input(doi)
    url = (
        f"{S2_API_BASE}/DOI:{quote(clean_doi, safe=':/')}"
        "/references?fields=title,authors,year,venue,externalIds&limit=500"
    )
    data: dict[str, Any] = {}
    for attempt in range(2):
        _pace_s2()
        try:
            with make_httpx_client(url, cfg) as client:
                resp = client.get(url)
                if resp.status_code == 429:
                    if attempt == 0 and backoff_429_s > 0:
                        time.sleep(backoff_429_s)
                        continue
                    return []
                if resp.status_code != 200:
                    return []
                data = resp.json() or {}
                break
        except Exception:
            return []

    refs: list[dict[str, Any]] = []
    for entry in data.get("data", []) or []:
        cited = (entry or {}).get("citedPaper") or {}
        if not cited:
            continue
        ext = cited.get("externalIds") or {}
        raw_doi = ext.get("DOI") or ext.get("doi")
        if not raw_doi and ext.get("ArXiv"):
            raw_doi = f"10.48550/arXiv.{ext['ArXiv']}"
        ref_doi = canonicalize_doi_input(str(raw_doi)).lower() if raw_doi else None
        if ref_doi and not DOI_RE.match(ref_doi):
            ref_doi = None
        authors = cited.get("authors") or []
        first_author = str(authors[0].get("name") or "") if authors and isinstance(authors[0], dict) else ""
        title = str(cited.get("title") or "")
        refs.append(
            {
                "doi": ref_doi,
                "key": str(cited.get("paperId") or ""),
                "unstructured": title,
                "title": title,
                "author": first_author,
                "year": str(cited.get("year") or ""),
                "journal": str(cited.get("venue") or ""),
                "volume": "",
                "first_page": "",
                "source": "semanticscholar",
            }
        )
    return refs


def _fetch_opencitations_references(doi: str, cfg: Config) -> list[dict[str, Any]]:
    clean_doi = canonicalize_doi_input(doi)
    url = f"{OPENCITATIONS_COCI_BASE}/{quote(clean_doi, safe='')}"
    try:
        with make_httpx_client(url, cfg) as client:
            resp = client.get(url)
            if resp.status_code != 200:
                return []
            rows = resp.json() or []
    except Exception:
        return []

    refs: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        cited_raw = str(row.get("cited") or "")
        # COCI returns space-separated or "doi:10.x/y" tokens
        m = DOI_SEARCH_RE.search(cited_raw)
        if not m:
            continue
        ref_doi = canonicalize_doi_input(m.group(0)).lower()
        if not DOI_RE.match(ref_doi):
            continue
        refs.append(
            {
                "doi": ref_doi,
                "key": str(row.get("oci") or ""),
                "unstructured": "",
                "title": "",
                "author": "",
                "year": str(row.get("creation") or "")[:4],
                "journal": "",
                "volume": "",
                "first_page": "",
                "source": "opencitations",
            }
        )
    return refs


def resolve_unstructured_reference(
    ref: dict[str, Any],
    *,
    cfg: Optional[Config] = None,
    user_agent: Optional[str] = None,
    client: Any = None,
) -> Optional[str]:
    """Resolve an unstructured or metadata-only reference to a verified DOI.

    Strict verification gate:
      - ``first_author_family`` must match
      - ``year`` must match
      - AND (``volume``/``first_page`` matches OR title token overlap >= 0.65)
    """
    eff_cfg = cfg or load_config()
    ua = user_agent or user_agent_from(eff_cfg)

    unstructured = str(ref.get("unstructured") or "").strip()
    ref_author = _first_author_family(str(ref.get("author") or ""))
    ref_year_raw = str(ref.get("year") or "").strip()
    ref_year = int(ref_year_raw[:4]) if ref_year_raw[:4].isdigit() else 0
    if not ref_year and unstructured:
        m_yr = re.search(r"\b(19\d{2}|20\d{2})\b", unstructured)
        if m_yr:
            ref_year = int(m_yr.group(1))
    ref_vol = str(ref.get("volume") or "").strip()
    ref_page = str(ref.get("first_page") or "").strip()
    ref_title = str(ref.get("title") or "").strip()

    # Fast check: maybe an arXiv ID or DOI is embedded in unstructured text
    if unstructured:
        m_doi = DOI_SEARCH_RE.search(unstructured)
        if m_doi:
            cand = canonicalize_doi_input(m_doi.group(0)).lower()
            if DOI_RE.match(cand):
                return cand
        m_arxiv = _ARXIV_IN_TEXT_RE.search(unstructured)
        if m_arxiv:
            return f"10.48550/arXiv.{m_arxiv.group(1)}".lower()

    query_parts = [unstructured] if unstructured else [
        str(ref.get("author") or ""),
        str(ref.get("year") or ""),
        str(ref.get("journal") or ""),
        ref_vol,
        ref_page,
        ref_title,
    ]
    query = " ".join(p for p in query_parts if p).strip()
    if len(query) < 6:
        return None

    def _verify_candidate(
        cand_doi: str,
        cand_authors: list[str],
        cand_year: int,
        cand_vol: str,
        cand_page: str,
        cand_title: str,
    ) -> bool:
        if not cand_doi or not DOI_RE.match(cand_doi):
            return False
        if ref_year and cand_year and abs(ref_year - cand_year) > 1:
            return False
        if ref_year and not cand_year:
            return False
        if ref_author:
            if not any(ref_author == _first_author_family(a) or ref_author in a.lower() for a in cand_authors):
                return False
        elif unstructured:
            # Ensure at least one candidate author surname appears in unstructured string
            if not any(len(a) >= 3 and a.lower() in unstructured.lower() for a in cand_authors):
                return False
        else:
            return False

        vol_page_match = bool(
            (ref_vol and cand_vol and ref_vol == cand_vol)
            or (ref_page and cand_page and ref_page == cand_page)
        )
        overlap_src = ref_title or unstructured
        title_ok = bool(cand_title and overlap_src and _title_overlap(overlap_src, cand_title) >= 0.65)
        return vol_page_match or title_ok

    # 1. Crossref query.bibliographic
    cr_url = f"{CROSSREF_API_BASE}?query.bibliographic={quote(query)}&rows=3"
    try:
        if client is not None:
            resp = client.get(cr_url)
        else:
            with make_httpx_client(cr_url, eff_cfg, headers={"User-Agent": ua}) as local_client:
                resp = local_client.get(cr_url)
        if resp.status_code == 200:
            for it in resp.json().get("message", {}).get("items", []) or []:
                cand_doi = canonicalize_doi_input(str(it.get("DOI") or "")).lower()
                cand_authors = [
                    str(a.get("family") or "")
                    for a in (it.get("author") or [])
                    if isinstance(a, dict) and a.get("family")
                ]
                cand_year = extract_year(it)
                cand_vol = str(it.get("volume") or "").strip()
                cand_page = str(it.get("page") or "").split("-")[0].strip()
                cand_title = (it.get("title") or [""])[0] if isinstance(it.get("title"), list) else str(it.get("title") or "")
                if _verify_candidate(cand_doi, cand_authors, cand_year, cand_vol, cand_page, cand_title):
                    return cand_doi
    except Exception:
        pass

    # 2. OpenAlex fallback
    oa_url = f"{OPENALEX_API_BASE}?search={quote(query)}&per-page=3"
    try:
        if client is not None:
            resp = client.get(oa_url)
        else:
            with make_httpx_client(oa_url, eff_cfg, headers={"User-Agent": ua}) as local_client:
                resp = local_client.get(oa_url)
        if resp.status_code == 200:
            for w in resp.json().get("results", []) or []:
                cand_doi = canonicalize_doi_input(str(w.get("doi") or "")).lower()
                cand_authors = [
                    str((au.get("author") or {}).get("display_name") or "").split()[-1]
                    for au in (w.get("authorships") or [])
                    if isinstance(au, dict)
                ]
                cand_year = int(w.get("publication_year") or 0)
                biblio = w.get("biblio") or {}
                cand_vol = str(biblio.get("volume") or "").strip()
                cand_page = str(biblio.get("first_page") or "").strip()
                cand_title = str(w.get("title") or "")
                if _verify_candidate(cand_doi, cand_authors, cand_year, cand_vol, cand_page, cand_title):
                    return cand_doi
    except Exception:
        pass

    return None


def _parse_reference_lines_from_text(text: str) -> list[dict[str, Any]]:
    """Parse numbered citations, DOIs, and arXiv IDs from a PDF References section."""
    lines = [ln.rstrip() for ln in text.splitlines()]
    start_idx = 0
    for idx, ln in enumerate(lines):
        if _REF_HEADING_RE.match(ln.strip()):
            start_idx = idx + 1

    ref_lines = lines[start_idx:] if start_idx > 0 else lines
    expanded_lines: list[str] = []
    for ln in ref_lines:
        s = ln.strip()
        if not s:
            continue
        # Handle inline `(2) Author...` transitions inside wrapped PDF lines
        sub_parts = _INLINE_PAREN_REF_SPLIT_RE.split(s)
        for sp in sub_parts:
            sp_s = sp.strip()
            if sp_s:
                expanded_lines.append(sp_s)

    entries: list[str] = []
    buf = ""
    for s in expanded_lines:
        m_start = _NUMBERED_REF_START_RE.match(s)
        if m_start:
            if buf:
                entries.append(buf.strip())
            buf = m_start.group(4).strip()
        else:
            buf = f"{buf} {s}".strip() if buf else s
    if buf:
        entries.append(buf.strip())

    section_joined = "\n".join(ref_lines)

    # If no numbered structure was detected, fall back to regex-scanning DOIs/arXiv IDs
    parsed: list[dict[str, Any]] = []
    seen_dois: set[str] = set()
    if len(entries) <= 1:
        for m in DOI_SEARCH_RE.finditer(section_joined):
            cand = canonicalize_doi_input(m.group(0)).lower()
            if DOI_RE.match(cand) and cand not in seen_dois:
                seen_dois.add(cand)
                parsed.append(
                    {
                        "doi": cand,
                        "key": "",
                        "unstructured": cand,
                        "author": "",
                        "year": "",
                        "journal": "",
                        "volume": "",
                        "first_page": "",
                        "source": "pdf_text",
                    }
                )
        for m in _ARXIV_IN_TEXT_RE.finditer(section_joined):
            ax_doi = f"10.48550/arXiv.{m.group(1)}".lower()
            if ax_doi not in seen_dois:
                seen_dois.add(ax_doi)
                parsed.append(
                    {
                        "doi": ax_doi,
                        "key": "",
                        "unstructured": m.group(0),
                        "author": "",
                        "year": "",
                        "journal": "",
                        "volume": "",
                        "first_page": "",
                        "source": "pdf_text",
                    }
                )
        return parsed

    for entry in entries:
        entry_dois: list[str] = []
        for m_doi in DOI_SEARCH_RE.finditer(entry):
            cand = canonicalize_doi_input(m_doi.group(0)).lower()
            if DOI_RE.match(cand) and cand not in entry_dois:
                entry_dois.append(cand)

        if len(entry_dois) > 1:
            # Multiple citations collapsed into one blob -> emit each DOI individually
            for d in entry_dois:
                if d not in seen_dois:
                    seen_dois.add(d)
                    parsed.append(
                        {
                            "doi": d,
                            "key": "",
                            "unstructured": d,
                            "author": "",
                            "year": "",
                            "journal": "",
                            "volume": "",
                            "first_page": "",
                            "source": "pdf_text",
                        }
                    )
            continue

        doi: Optional[str] = entry_dois[0] if entry_dois else None
        if not doi:
            m_ax = _ARXIV_IN_TEXT_RE.search(entry)
            if m_ax:
                doi = f"10.48550/arXiv.{m_ax.group(1)}".lower()
        if doi:
            seen_dois.add(doi)

        m_yr = re.search(r"\b(19\d{2}|20\d{2})\b", entry)
        yr = m_yr.group(1) if m_yr else ""
        parsed.append(
            {
                "doi": doi,
                "key": "",
                "unstructured": entry,
                "author": entry.split(",")[0][:60] if "," in entry else "",
                "year": yr,
                "journal": "",
                "volume": "",
                "first_page": "",
                "source": "pdf_text",
            }
        )

    # Safety net: never drop any DOI present in the References section even if line splitting missed it
    for m_doi in DOI_SEARCH_RE.finditer(section_joined):
        cand = canonicalize_doi_input(m_doi.group(0)).lower()
        if DOI_RE.match(cand) and cand not in seen_dois:
            seen_dois.add(cand)
            parsed.append(
                {
                    "doi": cand,
                    "key": "",
                    "unstructured": cand,
                    "author": "",
                    "year": "",
                    "journal": "",
                    "volume": "",
                    "first_page": "",
                    "source": "pdf_text",
                }
            )
    return parsed


def extract_refs_from_pdf(
    pdf_path: Path,
    *,
    cfg: Optional[Config] = None,
    resolve_unstructured: bool = False,
) -> list[dict[str, Any]]:
    """Local PyMuPDF fallback extracting References section DOIs/arXiv IDs/citations."""
    try:
        import fitz  # PyMuPDF
    except ImportError:
        return []

    path = Path(pdf_path)
    if not path.is_file():
        return []

    try:
        with fitz.open(path) as doc:
            pages_text = [doc[i].get_text("text") or "" for i in range(len(doc))]
    except Exception:
        return []

    # Locate last page containing a References heading; fallback to last 40% of pages
    ref_page_idx = None
    for idx in range(len(pages_text) - 1, -1, -1):
        for ln in pages_text[idx].splitlines():
            if _REF_HEADING_RE.match(ln.strip()):
                ref_page_idx = idx
                break
        if ref_page_idx is not None:
            break

    if ref_page_idx is not None:
        section_text = "\n".join(pages_text[ref_page_idx:])
    else:
        tail_start = max(0, int(len(pages_text) * 0.6))
        section_text = "\n".join(pages_text[tail_start:])

    refs = _parse_reference_lines_from_text(section_text)
    if resolve_unstructured:
        for r in refs:
            if not r.get("doi"):
                r["doi"] = resolve_unstructured_reference(r, cfg=cfg)
    return refs


def extract_refs_via_grobid(
    pdf_path: Path,
    grobid_url: str,
    *,
    cfg: Optional[Config] = None,
) -> list[dict[str, Any]]:
    """Optional GROBID hook: POST PDF to ``/api/processReferences`` and parse TEI-XML."""
    base = (grobid_url or "").strip().rstrip("/")
    path = Path(pdf_path)
    if not base or not path.is_file():
        return []

    eff_cfg = cfg or load_config()
    alive_url = f"{base}/api/isalive"
    proc_url = f"{base}/api/processReferences"
    try:
        with make_httpx_client(alive_url, eff_cfg, timeout=5.0) as client:
            alive = client.get(alive_url)
            if alive.status_code != 200:
                return []
        with make_httpx_client(proc_url, eff_cfg, timeout=60.0) as client:
            with open(path, "rb") as f:
                resp = client.post(proc_url, files={"input": (path.name, f, "application/pdf")})
            if resp.status_code != 200 or not resp.text.strip():
                return []
            xml_text = resp.text
    except Exception:
        return []

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    ns = {"tei": "http://www.tei-c.org/ns/1.0"}
    refs: list[dict[str, Any]] = []
    for bibl in root.findall(".//tei:biblStruct", ns):
        doi = None
        for idno in bibl.findall(".//tei:idno", ns):
            if str(idno.attrib.get("type", "")).upper() == "DOI" and idno.text:
                cand = canonicalize_doi_input(idno.text).lower()
                if DOI_RE.match(cand):
                    doi = cand
                    break

        title_el = bibl.find(".//tei:analytic/tei:title", ns) or bibl.find(".//tei:title", ns)
        title = "".join(title_el.itertext()).strip() if title_el is not None else ""
        surname_el = bibl.find(".//tei:author/tei:persName/tei:surname", ns)
        first_author = surname_el.text.strip() if (surname_el is not None and surname_el.text) else ""
        date_el = bibl.find(".//tei:imprint/tei:date", ns)
        year = ""
        if date_el is not None:
            when = date_el.attrib.get("when") or (date_el.text or "")
            m_yr = re.search(r"\b(19\d{2}|20\d{2})\b", when)
            if m_yr:
                year = m_yr.group(1)
        journal_el = bibl.find(".//tei:monogr/tei:title", ns)
        journal = "".join(journal_el.itertext()).strip() if journal_el is not None else ""
        vol_el = bibl.find(".//tei:biblScope[@unit='volume']", ns)
        volume = vol_el.text.strip() if (vol_el is not None and vol_el.text) else ""
        page_el = bibl.find(".//tei:biblScope[@unit='page']", ns)
        first_page = ""
        if page_el is not None:
            first_page = page_el.attrib.get("from") or (page_el.text or "").split("-")[0].strip()

        refs.append(
            {
                "doi": doi,
                "key": bibl.attrib.get("{http://www.w3.org/XML/1998/namespace}id", ""),
                "unstructured": title,
                "title": title,
                "author": first_author,
                "year": year,
                "journal": journal,
                "volume": volume,
                "first_page": first_page,
                "source": "grobid",
            }
        )
    return refs


def _dedupe_and_merge_refs(raw_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate and merge reference dicts by normalized DOI and metadata tuple."""
    merged: list[dict[str, Any]] = []
    doi_index: dict[str, int] = {}
    meta_index: dict[tuple[str, str, str], int] = {}

    for item in raw_items:
        raw_doi = item.get("doi")
        norm_doi = normalize_doi(raw_doi) if raw_doi else ""
        if norm_doi and not DOI_RE.match(norm_doi):
            norm_doi = ""

        fam = _first_author_family(str(item.get("author") or ""))
        yr = str(item.get("year") or "")[:4]
        anchor = _norm_token(str(item.get("title") or ""))[:60] or str(item.get("first_page") or "").strip()
        meta_key = (fam, yr, anchor) if (fam and yr and anchor) else None

        existing_idx: Optional[int] = None
        if norm_doi and norm_doi in doi_index:
            existing_idx = doi_index[norm_doi]
        elif meta_key and meta_key in meta_index:
            existing_idx = meta_index[meta_key]

        if existing_idx is not None:
            cur = merged[existing_idx]
            if not cur.get("doi") and norm_doi:
                cur["doi"] = norm_doi
                doi_index[norm_doi] = existing_idx
            for field_name in ("unstructured", "title", "author", "year", "journal", "volume", "first_page", "key"):
                if not cur.get(field_name) and item.get(field_name):
                    cur[field_name] = item[field_name]
            continue

        copy_item = {
            "doi": norm_doi or None,
            "key": str(item.get("key") or ""),
            "unstructured": str(item.get("unstructured") or ""),
            "author": str(item.get("author") or ""),
            "year": str(item.get("year") or ""),
            "journal": str(item.get("journal") or ""),
            "volume": str(item.get("volume") or ""),
            "first_page": str(item.get("first_page") or ""),
        }
        if item.get("title"):
            copy_item["title"] = str(item["title"])
        if item.get("source"):
            copy_item["source"] = str(item["source"])

        idx = len(merged)
        merged.append(copy_item)
        if norm_doi:
            doi_index[norm_doi] = idx
        if meta_key:
            meta_index[meta_key] = idx

    return merged


def _doi_rate(items: list[dict[str, Any]]) -> float:
    if not items:
        return 0.0
    with_doi = sum(1 for it in items if it.get("doi"))
    return with_doi / len(items)


def extract_references(
    parent_doi: str,
    user_agent: Optional[str] = None,
    *,
    cfg: Optional[Config] = None,
    pdf_path: Optional[Path] = None,
    grobid_url: Optional[str] = None,
    resolve_unstructured: bool = True,
) -> dict[str, Any]:
    """Extract reference list for *parent_doi* via Crossref -> OpenAlex -> S2 -> OpenCitations -> PDF/GROBID."""
    eff_cfg = cfg or load_config()
    ua = user_agent or user_agent_from(eff_cfg)
    canonical_parent = canonicalize_doi_input(parent_doi)

    parent_title = ""
    collected: list[dict[str, Any]] = []
    sources_used: list[str] = []

    # 1. Crossref
    cr_parent = fetch_crossref(canonical_parent, ua, cfg=eff_cfg) if canonical_parent else {}
    if cr_parent:
        titles = cr_parent.get("title") or []
        parent_title = titles[0] if isinstance(titles, list) and titles else str(titles or "")
        for ref in cr_parent.get("reference", []) or []:
            raw_doi = ref.get("DOI")
            collected.append(
                {
                    "doi": canonicalize_doi_input(raw_doi).lower() if raw_doi else None,
                    "key": ref.get("key", ""),
                    "unstructured": ref.get("unstructured", ""),
                    "author": ref.get("author", ""),
                    "year": ref.get("year", ""),
                    "journal": ref.get("journal-title", ""),
                    "volume": ref.get("volume", ""),
                    "first_page": ref.get("first-page", ""),
                    "source": "crossref",
                }
            )
        if collected:
            sources_used.append("crossref")

    # 2. OpenAlex (when empty OR DOI rate < 50%)
    if canonical_parent and (not collected or _doi_rate(collected) < 0.5):
        oa_title, oa_refs = _fetch_openalex_references(canonical_parent, eff_cfg, ua)
        if oa_title and not parent_title:
            parent_title = oa_title
        if oa_refs:
            collected.extend(oa_refs)
            sources_used.append("openalex")

    deduped = _dedupe_and_merge_refs(collected)

    # 3. Semantic Scholar (when empty OR DOI rate < 50%)
    if canonical_parent and (not deduped or _doi_rate(deduped) < 0.5):
        s2_refs = _fetch_s2_references(canonical_parent, eff_cfg)
        if s2_refs:
            collected.extend(s2_refs)
            sources_used.append("semanticscholar")
            deduped = _dedupe_and_merge_refs(collected)

    # 4. OpenCitations COCI (when still empty OR DOI rate < 50%)
    if canonical_parent and (not deduped or _doi_rate(deduped) < 0.5):
        coci_refs = _fetch_opencitations_references(canonical_parent, eff_cfg)
        if coci_refs:
            collected.extend(coci_refs)
            sources_used.append("opencitations")
            deduped = _dedupe_and_merge_refs(collected)

    # 5. Optional GROBID hook / Local PyMuPDF fallback when PDF provided & APIs returned 0 refs
    eff_grobid = grobid_url if grobid_url is not None else eff_cfg.grobid.url
    if pdf_path is not None and not deduped:
        if eff_grobid:
            grobid_refs = extract_refs_via_grobid(Path(pdf_path), eff_grobid, cfg=eff_cfg)
            if grobid_refs:
                collected.extend(grobid_refs)
                sources_used.append("grobid")
                deduped = _dedupe_and_merge_refs(collected)
        if not deduped:
            pdf_refs = extract_refs_from_pdf(Path(pdf_path), cfg=eff_cfg, resolve_unstructured=False)
            if pdf_refs:
                collected.extend(pdf_refs)
                sources_used.append("pdf_text")
                deduped = _dedupe_and_merge_refs(collected)

    # 6. Unstructured / metadata-only resolution (reuse one pooled client to avoid per-ref TLS handshakes)
    if resolve_unstructured:
        unresolved_items = [
            item
            for item in deduped
            if not item.get("doi")
            and (item.get("unstructured") or (item.get("author") and item.get("year")))
        ]
        if unresolved_items:
            with make_httpx_client(
                CROSSREF_API_BASE,
                eff_cfg,
                timeout=min(12.0, float(eff_cfg.network.request_timeout_s)),
                headers={"User-Agent": ua},
            ) as shared_client:
                for item in unresolved_items:
                    resolved_doi = resolve_unstructured_reference(
                        item,
                        cfg=eff_cfg,
                        user_agent=ua,
                        client=shared_client,
                    )
                    if resolved_doi:
                        item["doi"] = resolved_doi
            deduped = _dedupe_and_merge_refs(deduped)

    # Assign sequential integer IDs starting at 1
    references: list[dict[str, Any]] = []
    no_doi_count = 0
    for idx, item in enumerate(deduped, 1):
        doi_val = item.get("doi") or None
        if not doi_val:
            no_doi_count += 1
        references.append(
            {
                "id": idx,
                "doi": doi_val,
                "key": item.get("key", ""),
                "unstructured": item.get("unstructured", ""),
                "author": item.get("author", ""),
                "year": item.get("year", ""),
                "journal": item.get("journal", ""),
                "volume": item.get("volume", ""),
                "first_page": item.get("first_page", ""),
            }
        )

    from ref_downloader.pipeline.validate import clean_metadata_text

    return {
        "parent_doi": canonical_parent,
        "parent_title": clean_metadata_text(parent_title) or "(no title)",
        "extracted_at": datetime.now().isoformat(timespec="seconds"),
        "sources": sources_used,
        "total": len(references),
        "with_doi": len(references) - no_doi_count,
        "without_doi": no_doi_count,
        "references": references,
    }


__all__ = [
    "doi_to_project_name",
    "extract_references",
    "extract_refs_from_pdf",
    "extract_refs_via_grobid",
    "fetch_crossref",
    "resolve_unstructured_reference",
]
