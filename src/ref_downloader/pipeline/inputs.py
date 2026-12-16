"""Mode A (DOI / single PDF) and native Mode B input resolution (Step 0, B.0-B.3)."""

from __future__ import annotations

import csv
import json
import io
import re
import shutil
import sqlite3
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

import bibtexparser
from rapidfuzz import fuzz

from ref_downloader.config import Config, load_config, user_agent_from
from ref_downloader.models import (
    DOI_RE,
    DOI_SEARCH_RE,
    canonicalize_doi_input,
    doi_to_project_name,
    extract_year,
    looks_like_doi,
    normalize_doi,
)
from ref_downloader.network import make_httpx_client

CROSSREF_WORKS_API = "https://api.crossref.org/works"
OPENALEX_WORKS_API = "https://api.openalex.org/works"
S2_PAPER_API = "https://api.semanticscholar.org/graph/v1/paper"
PUBMED_ESUMMARY_API = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"

ARXIV_PREFIX_RE = re.compile(
    r"^(?:arxiv:\s*|https?://(?:www\.)?arxiv\.org/(?:abs|pdf)/)([a-z\-]+(?:/[0-9]{7})|[0-9]{4}\.[0-9]{4,5}(?:v\d+)?)(?:\.pdf)?$",
    re.IGNORECASE,
)
ARXIV_BARE_NEW_RE = re.compile(r"^([0-9]{4}\.[0-9]{4,5}(?:v\d+)?)$")
PMID_PREFIX_RE = re.compile(
    r"^(?:pmid:\s*|https?://pubmed\.ncbi\.nlm\.nih\.gov/)(\d+)/?$",
    re.IGNORECASE,
)
S2_PREFIX_RE = re.compile(
    r"^(?:s2:\s*([0-9a-f]{40})|corpusid:\s*(\d+))$",
    re.IGNORECASE,
)

# Simple process-wide Semantic Scholar pace tracker (<= 1 req/s unauthenticated)
_LAST_S2_CALL_TS: float = 0.0


def _pace_s2(min_interval: float = 1.05) -> None:
    global _LAST_S2_CALL_TS
    now = time.monotonic()
    wait = min_interval - (now - _LAST_S2_CALL_TS)
    if wait > 0:
        time.sleep(wait)
    _LAST_S2_CALL_TS = time.monotonic()


_INVISIBLE_STEP0_RE = re.compile(r"[\u200b-\u200d\u2060\ufeff]")
# Split semicolons/tabs EXCEPT inside legacy SICI DOIs like `3.0.CO;2-5`
_SEMICOLON_SPLIT_RE = re.compile(r"(?i)(?<!\.co);|\t+")


def _normalize_step0_text(raw: str) -> str:
    """Apply Step-0 Unicode/punctuation normalization across an arbitrary input block."""
    text = _INVISIBLE_STEP0_RE.sub("", (raw or "")).replace("\u00a0", " ")
    text = text.replace("／", "/").replace("：", ":").replace("．", ".")
    text = (
        text.replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2018", "'")
        .replace("\u2019", "'")
    )
    return text


def _token_overlap_ratio(query_title: str, candidate_title: str) -> float:
    q_norm = re.sub(r"[^\w\s]", " ", (query_title or "").lower()).strip()
    c_norm = re.sub(r"[^\w\s]", " ", (candidate_title or "").lower()).strip()
    if not q_norm or not c_norm:
        return 0.0
    q_tokens = set(q_norm.split())
    c_tokens = set(c_norm.split())
    jaccard = len(q_tokens & c_tokens) / max(1, len(q_tokens | c_tokens))
    rf = fuzz.token_set_ratio(q_norm, c_norm) / 100.0
    return max(jaccard, rf * 0.99 if len(q_tokens) >= 3 else jaccard)


@dataclass
class ParsedInputItem:
    """Normalized entry produced by Mode A/B input parsers before validation."""

    raw: str
    kind: str  # doi | arxiv | pmid | s2 | title | query | pdf | unresolvable
    doi: Optional[str] = None
    title: str = ""
    authors: str = ""
    year: int = 0
    journal: str = ""
    volume: str = ""
    pages: str = ""
    source: str = "B.1"  # B.0 | B.1 | B.2 | B.3 | bib | ris | zotero | pdf
    confidence: str = "high"  # high | low | unresolved
    error: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_identifier_token(token: str) -> ParsedInputItem:
    """Classify and canonicalize a single identifier or text token (Step 0 + B.0/B.1)."""
    raw = (token or "").strip()
    if not raw:
        return ParsedInputItem(
            raw=raw,
            kind="unresolvable",
            source="B.0",
            confidence="unresolved",
            error="empty_input",
        )

    normalized = _normalize_step0_text(raw).strip()

    # Check direct / URL / wrapped DOI
    doi_cand = canonicalize_doi_input(normalized)
    if doi_cand and DOI_RE.match(doi_cand):
        return ParsedInputItem(
            raw=raw,
            kind="doi",
            doi=doi_cand.lower(),
            source="B.1",
            confidence="high",
        )

    # Check arXiv:<id> or arxiv.org URL or bare YYMM.NNNNN
    stripped_wrap = normalized.strip("{}<>()[]\"'.,;")
    m_arxiv = ARXIV_PREFIX_RE.match(stripped_wrap) or ARXIV_BARE_NEW_RE.match(stripped_wrap)
    if m_arxiv:
        arxiv_id = m_arxiv.group(1)
        return ParsedInputItem(
            raw=raw,
            kind="arxiv",
            doi=f"10.48550/arXiv.{arxiv_id}".lower(),
            source="B.0",
            confidence="high",
            metadata={"arxiv_id": arxiv_id},
        )

    # Check PMID:<id> or PubMed URL
    m_pmid = PMID_PREFIX_RE.match(stripped_wrap)
    if m_pmid:
        pmid = m_pmid.group(1)
        return ParsedInputItem(
            raw=raw,
            kind="pmid",
            doi=None,
            source="B.0",
            confidence="unresolved",
            metadata={"pmid": pmid},
        )

    # Check S2:<sha> or corpusId:<n>
    m_s2 = S2_PREFIX_RE.match(stripped_wrap)
    if m_s2:
        s2_id = m_s2.group(1) if m_s2.group(1) else f"CorpusId:{m_s2.group(2)}"
        return ParsedInputItem(
            raw=raw,
            kind="s2",
            doi=None,
            source="B.0",
            confidence="unresolved",
            metadata={"s2_id": s2_id},
        )

    # Search embedded DOI inside a noisy string
    m_emb = DOI_SEARCH_RE.search(normalized)
    if m_emb:
        emb = canonicalize_doi_input(m_emb.group(0))
        if emb and DOI_RE.match(emb):
            return ParsedInputItem(
                raw=raw,
                kind="doi",
                doi=emb.lower(),
                source="B.1",
                confidence="high",
            )

    # Otherwise treat as title/citation string if it looks substantial
    if len(stripped_wrap) >= 8 and any(ch.isalpha() for ch in stripped_wrap):
        return ParsedInputItem(
            raw=raw,
            kind="title",
            title=stripped_wrap,
            source="B.2",
            confidence="unresolved",
        )

    return ParsedInputItem(
        raw=raw,
        kind="unresolvable",
        source="B.0",
        confidence="unresolved",
        error="unresolvable_identifier",
    )


def resolve_pmid_to_doi(pmid: str, *, cfg: Optional[Config] = None) -> tuple[Optional[str], dict[str, Any]]:
    """Lookup a PubMed ID via NCBI E-utilities esummary API and return (doi, meta)."""
    clean_pmid = re.sub(r"\D", "", str(pmid or ""))
    if not clean_pmid:
        return None, {}

    url = f"{PUBMED_ESUMMARY_API}?db=pubmed&id={clean_pmid}&retmode=json"
    try:
        with make_httpx_client(url, cfg) as client:
            resp = client.get(url)
            if resp.status_code != 200:
                return None, {}
            payload = resp.json()
    except Exception:
        return None, {}

    result = payload.get("result", {})
    rec = result.get(clean_pmid)
    if not isinstance(rec, dict):
        return None, {}

    doi: Optional[str] = None
    for aid in rec.get("articleids", []) or []:
        if isinstance(aid, dict) and str(aid.get("idtype", "")).lower() == "doi":
            cand = canonicalize_doi_input(str(aid.get("value", "")))
            if cand and DOI_RE.match(cand):
                doi = cand.lower()
                break

    year_val = 0
    pubdate = str(rec.get("pubdate") or "")
    m_yr = re.search(r"\b(19\d{2}|20\d{2})\b", pubdate)
    if m_yr:
        year_val = int(m_yr.group(1))

    authors_list = [
        str(a.get("name", ""))
        for a in (rec.get("authors") or [])
        if isinstance(a, dict) and a.get("name")
    ]
    meta = {
        "title": str(rec.get("title") or "").rstrip("."),
        "journal": str(rec.get("fulljournalname") or rec.get("source") or ""),
        "year": year_val,
        "authors": ", ".join(authors_list),
        "pmid": clean_pmid,
    }
    return doi, meta


def resolve_s2_to_doi(
    s2_id: str,
    *,
    cfg: Optional[Config] = None,
    backoff_429_s: float = 30.0,
) -> tuple[Optional[str], dict[str, Any]]:
    """Lookup a Semantic Scholar ID (SHA or CorpusId:N) to DOI with 1 req/s rate limit."""
    clean_id = (s2_id or "").strip()
    if not clean_id:
        return None, {}
    url = f"{S2_PAPER_API}/{quote(clean_id, safe=':')}?fields=title,year,venue,authors,externalIds"

    for attempt in range(2):
        _pace_s2()
        try:
            with make_httpx_client(url, cfg) as client:
                resp = client.get(url)
                if resp.status_code == 429:
                    if attempt == 0 and backoff_429_s > 0:
                        time.sleep(backoff_429_s)
                        continue
                    return None, {"error": "ss_rate_limited"}
                if resp.status_code != 200:
                    return None, {}
                data = resp.json()
                break
        except Exception:
            return None, {}
    else:
        return None, {"error": "ss_rate_limited"}

    ext = data.get("externalIds") or {}
    raw_doi = ext.get("DOI") or ext.get("doi")
    doi: Optional[str] = None
    if raw_doi:
        cand = canonicalize_doi_input(str(raw_doi))
        if cand and DOI_RE.match(cand):
            doi = cand.lower()
    elif ext.get("ArXiv"):
        doi = f"10.48550/arXiv.{ext['ArXiv']}".lower()

    authors = ", ".join(
        str(a.get("name", ""))
        for a in (data.get("authors") or [])
        if isinstance(a, dict) and a.get("name")
    )
    meta = {
        "title": str(data.get("title") or ""),
        "year": int(data.get("year") or 0),
        "journal": str(data.get("venue") or ""),
        "authors": authors,
        "s2_id": clean_id,
    }
    return doi, meta


def _resolve_arxiv_published_doi(arxiv_id: str, *, cfg: Optional[Config] = None) -> Optional[str]:
    """Check Crossref if an arXiv preprint has a published journal DOI; else return canonical arXiv DOI."""
    canonical_arxiv_doi = f"10.48550/arXiv.{arxiv_id}".lower()
    if cfg is None:
        return canonical_arxiv_doi
    ua = user_agent_from(cfg)
    url = f"{CROSSREF_WORKS_API}?query.bibliographic={quote(arxiv_id)}&rows=3"
    try:
        with make_httpx_client(url, cfg, headers={"User-Agent": ua}) as client:
            resp = client.get(url)
            if resp.status_code != 200:
                return canonical_arxiv_doi
            items = resp.json().get("message", {}).get("items", []) or []
            for item in items:
                raw_doi = str(item.get("DOI") or "")
                cand = canonicalize_doi_input(raw_doi).lower()
                if not cand or cand.startswith("10.48550/"):
                    continue
                # Accept only if arXiv id explicitly appears in URL/relation/alternative-id
                serialized = str(item).lower()
                if arxiv_id.lower() in serialized and DOI_RE.match(cand):
                    return cand
    except Exception:
        pass
    return canonical_arxiv_doi


def lookup_title_to_doi(
    title: str,
    *,
    author: str = "",
    year: int = 0,
    cfg: Optional[Config] = None,
) -> dict[str, Any]:
    """Mode B.2 title -> DOI lookup with Crossref -> OpenAlex cascade and confidence grading."""
    clean_title = (title or "").strip()
    if not clean_title:
        return {"doi": None, "confidence": "unresolved", "matched_title": "", "source": "B.2", "error": "empty_title"}

    eff_cfg = cfg or load_config()
    ua = user_agent_from(eff_cfg)
    url = f"{CROSSREF_WORKS_API}?query.title={quote(clean_title)}&rows=5&mailto={quote(eff_cfg.crossref.mailto)}"

    items: list[dict[str, Any]] = []
    try:
        with make_httpx_client(url, eff_cfg, headers={"User-Agent": ua}) as client:
            resp = client.get(url)
            if resp.status_code == 200:
                items = resp.json().get("message", {}).get("items", []) or []
    except Exception:
        items = []

    if items:
        top1 = items[0]
        top1_title = (top1.get("title") or [""])[0] if isinstance(top1.get("title"), list) else str(top1.get("title") or "")
        top1_score = float(top1.get("score") or 0.0)
        top2_score = float(items[1].get("score") or 0.0) if len(items) > 1 else 0.0
        score_ratio = (top1_score / top2_score) if top2_score > 0 else 999.0
        overlap = _token_overlap_ratio(clean_title, top1_title)

        author_ok = True
        if author:
            target_last = author.strip().split(",")[0].split()[-1].lower()
            cand_families = [
                str(a.get("family") or "").lower()
                for a in (top1.get("author") or [])
                if isinstance(a, dict)
            ]
            author_ok = any(target_last in fam or fam in target_last for fam in cand_families if fam)

        year_ok = True
        cand_year = extract_year(top1)
        if year and cand_year:
            year_ok = abs(int(year) - int(cand_year)) <= 1

        raw_doi = canonicalize_doi_input(str(top1.get("DOI") or "")).lower()
        if raw_doi and DOI_RE.match(raw_doi):
            if overlap >= 0.50 and score_ratio >= 1.5 and author_ok and year_ok:
                conf = "high"
            elif overlap >= 0.35:
                conf = "low"
            else:
                conf = "unresolved"
            if conf != "unresolved":
                return {
                    "doi": raw_doi,
                    "confidence": conf,
                    "matched_title": top1_title,
                    "year": cand_year,
                    "overlap": round(overlap, 3),
                    "score_ratio": round(score_ratio, 3),
                    "source": "B.2:crossref",
                }

    # OpenAlex fallback
    oa_url = f"{OPENALEX_WORKS_API}?search={quote(clean_title)}&per-page=5"
    try:
        with make_httpx_client(oa_url, eff_cfg, headers={"User-Agent": ua}) as client:
            resp = client.get(oa_url)
            if resp.status_code == 200:
                oa_results = resp.json().get("results", []) or []
                for work in oa_results:
                    w_doi = canonicalize_doi_input(str(work.get("doi") or "")).lower()
                    w_title = str(work.get("title") or "")
                    overlap = _token_overlap_ratio(clean_title, w_title)
                    if w_doi and DOI_RE.match(w_doi) and overlap >= 0.50:
                        cand_year = int(work.get("publication_year") or 0)
                        year_ok = (not year) or (not cand_year) or abs(year - cand_year) <= 1
                        author_ok = True
                        if author:
                            target_last = author.strip().split(",")[0].split()[-1].lower()
                            auth_names = [
                                str((au.get("author") or {}).get("display_name") or "").lower()
                                for au in (work.get("authorships") or [])
                                if isinstance(au, dict)
                            ]
                            author_ok = any(target_last in n for n in auth_names)
                        conf = "high" if (overlap >= 0.75 and author_ok and year_ok) else "low"
                        return {
                            "doi": w_doi,
                            "confidence": conf,
                            "matched_title": w_title,
                            "year": cand_year,
                            "overlap": round(overlap, 3),
                            "source": "B.2:openalex",
                        }
    except Exception:
        pass

    return {
        "doi": None,
        "confidence": "unresolved",
        "matched_title": "",
        "source": "B.2",
        "error": "no_match",
    }


def discover_papers(
    query: str,
    *,
    limit: int = 20,
    cfg: Optional[Config] = None,
    backoff_429_s: float = 30.0,
) -> list[ParsedInputItem]:
    """Mode B.3 abstract discovery ladder: Crossref -> OpenAlex -> Semantic Scholar."""
    clean_query = (query or "").strip()
    if not clean_query:
        return []

    eff_cfg = cfg or load_config()
    ua = user_agent_from(eff_cfg)
    results: list[ParsedInputItem] = []
    seen_dois: set[str] = set()

    def _add(item: ParsedInputItem) -> None:
        if item.doi:
            key = normalize_doi(item.doi)
            if key in seen_dois:
                return
            seen_dois.add(key)
        results.append(item)

    # 1. Crossref
    cr_url = f"{CROSSREF_WORKS_API}?query.bibliographic={quote(clean_query)}&rows={min(limit, 50)}"
    try:
        with make_httpx_client(cr_url, eff_cfg, headers={"User-Agent": ua}) as client:
            resp = client.get(cr_url)
            if resp.status_code == 200:
                for it in resp.json().get("message", {}).get("items", []) or []:
                    doi = canonicalize_doi_input(str(it.get("DOI") or "")).lower()
                    if not doi or not DOI_RE.match(doi):
                        continue
                    title = (it.get("title") or [""])[0] if isinstance(it.get("title"), list) else str(it.get("title") or "")
                    journal = (it.get("container-title") or [""])[0] if isinstance(it.get("container-title"), list) else str(it.get("container-title") or "")
                    authors = ", ".join(
                        f"{a.get('family', '')} {a.get('given', '')}".strip()
                        for a in (it.get("author") or [])[:5]
                        if isinstance(a, dict)
                    )
                    _add(
                        ParsedInputItem(
                            raw=clean_query,
                            kind="doi",
                            doi=doi,
                            title=title,
                            authors=authors,
                            year=extract_year(it),
                            journal=journal,
                            source="B.3:crossref",
                            confidence="high",
                        )
                    )
    except Exception:
        pass

    # 2. OpenAlex
    if len(results) < limit:
        oa_url = f"{OPENALEX_WORKS_API}?search={quote(clean_query)}&per-page={min(limit, 50)}"
        try:
            with make_httpx_client(oa_url, eff_cfg, headers={"User-Agent": ua}) as client:
                resp = client.get(oa_url)
                if resp.status_code == 200:
                    for w in resp.json().get("results", []) or []:
                        doi = canonicalize_doi_input(str(w.get("doi") or "")).lower()
                        if not doi or not DOI_RE.match(doi):
                            continue
                        loc = w.get("primary_location") or {}
                        src = (loc.get("source") or {}) if isinstance(loc, dict) else {}
                        authors = ", ".join(
                            str((au.get("author") or {}).get("display_name") or "")
                            for au in (w.get("authorships") or [])[:5]
                            if isinstance(au, dict)
                        )
                        _add(
                            ParsedInputItem(
                                raw=clean_query,
                                kind="doi",
                                doi=doi,
                                title=str(w.get("title") or ""),
                                authors=authors,
                                year=int(w.get("publication_year") or 0),
                                journal=str(src.get("display_name") or ""),
                                source="B.3:openalex",
                                confidence="high",
                            )
                        )
        except Exception:
            pass

    # 3. Semantic Scholar
    if len(results) < limit:
        s2_url = (
            f"{S2_PAPER_API}/search?query={quote(clean_query)}"
            f"&limit={min(limit, 50)}&fields=title,year,venue,authors,externalIds"
        )
        for attempt in range(2):
            _pace_s2()
            try:
                with make_httpx_client(s2_url, eff_cfg) as client:
                    resp = client.get(s2_url)
                    if resp.status_code == 429:
                        if attempt == 0 and backoff_429_s > 0:
                            time.sleep(backoff_429_s)
                            continue
                        break
                    if resp.status_code == 200:
                        for p in resp.json().get("data", []) or []:
                            ext = p.get("externalIds") or {}
                            raw_doi = ext.get("DOI") or (f"10.48550/arXiv.{ext['ArXiv']}" if ext.get("ArXiv") else "")
                            doi = canonicalize_doi_input(str(raw_doi)).lower()
                            if not doi or not DOI_RE.match(doi):
                                continue
                            authors = ", ".join(
                                str(a.get("name", ""))
                                for a in (p.get("authors") or [])[:5]
                                if isinstance(a, dict)
                            )
                            _add(
                                ParsedInputItem(
                                    raw=clean_query,
                                    kind="doi",
                                    doi=doi,
                                    title=str(p.get("title") or ""),
                                    authors=authors,
                                    year=int(p.get("year") or 0),
                                    journal=str(p.get("venue") or ""),
                                    source="B.3:s2",
                                    confidence="high",
                                )
                            )
                    break
            except Exception:
                break

    return results[:limit]


def parse_bibtex_file(
    source: Path | str,
    *,
    resolve_missing_titles: bool = False,
    cfg: Optional[Config] = None,
) -> list[ParsedInputItem]:
    """Parse a BibTeX file path or raw BibTeX content into normalized ParsedInputItems."""
    if isinstance(source, Path) or (isinstance(source, str) and "\n" not in source and Path(source).is_file()):
        text = Path(source).read_text(encoding="utf-8", errors="replace")
    else:
        text = str(source)

    text = _normalize_step0_text(text)
    parser = bibtexparser.bparser.BibTexParser(common_strings=True)
    parser.ignore_nonstandard_types = False
    db = bibtexparser.loads(text, parser=parser)

    items: list[ParsedInputItem] = []
    for entry in db.entries:
        raw_doi = str(entry.get("doi") or "").strip()
        doi = canonicalize_doi_input(raw_doi).lower() if raw_doi else ""
        if doi and not DOI_RE.match(doi):
            doi = ""

        eprint = str(entry.get("eprint") or "").strip()
        archive_prefix = str(entry.get("archiveprefix") or "").strip().lower()
        if not doi and eprint and (archive_prefix == "arxiv" or ARXIV_BARE_NEW_RE.match(eprint)):
            doi = f"10.48550/arXiv.{eprint}".lower()

        title = re.sub(r"[{}]+", "", str(entry.get("title") or "")).strip()
        author = re.sub(r"[{}]+", "", str(entry.get("author") or "")).strip()
        journal = re.sub(r"[{}]+", "", str(entry.get("journal") or entry.get("booktitle") or "")).strip()
        volume = str(entry.get("volume") or "").strip()
        pages = str(entry.get("pages") or "").strip()
        yr_str = str(entry.get("year") or "").strip()
        year = int(yr_str) if yr_str.isdigit() else 0

        if doi:
            items.append(
                ParsedInputItem(
                    raw=raw_doi or entry.get("ID", ""),
                    kind="doi",
                    doi=doi,
                    title=title,
                    authors=author,
                    year=year,
                    journal=journal,
                    volume=volume,
                    pages=pages,
                    source="bib",
                    confidence="high",
                )
            )
        elif title:
            items.append(
                ParsedInputItem(
                    raw=title,
                    kind="title",
                    doi=None,
                    title=title,
                    authors=author,
                    year=year,
                    journal=journal,
                    volume=volume,
                    pages=pages,
                    source="bib",
                    confidence="unresolved",
                )
            )

    # Fallback rule: if < 50% have DOIs and title lookup requested, resolve missing via B.2
    if items and resolve_missing_titles:
        with_doi = sum(1 for it in items if it.doi)
        if with_doi < (len(items) * 0.5) or any(not it.doi and it.title for it in items):
            for it in items:
                if not it.doi and it.title:
                    res = lookup_title_to_doi(it.title, author=it.authors, year=it.year, cfg=cfg)
                    if res.get("doi"):
                        it.doi = res["doi"]
                        it.kind = "doi"
                        it.confidence = res.get("confidence", "low")
                        it.source = str(res.get("source") or "B.2")
                    else:
                        it.error = str(res.get("error") or "no_match")
    return items


def parse_ris_file(
    source: Path | str,
    *,
    resolve_missing_titles: bool = False,
    cfg: Optional[Config] = None,
) -> list[ParsedInputItem]:
    """Parse an RIS file path or raw RIS text into normalized ParsedInputItems."""
    if isinstance(source, Path) or (isinstance(source, str) and "\n" not in source and Path(source).is_file()):
        text = Path(source).read_text(encoding="utf-8", errors="replace")
    else:
        text = str(source)

    text = _normalize_step0_text(text)
    records: list[dict[str, Any]] = []
    current: dict[str, Any] = {"authors": []}

    for line in text.splitlines():
        m = re.match(r"^([A-Z0-9]{2})\s{1,2}-\s?(.*)$", line)
        if not m:
            continue
        tag, val = m.group(1), m.group(2).strip()
        if tag == "TY":
            if current.get("doi") or current.get("title"):
                records.append(current)
            current = {"authors": [], "ty": val}
        elif tag == "ER":
            if current.get("doi") or current.get("title"):
                records.append(current)
            current = {"authors": []}
        elif tag in ("DO", "DI"):
            current["doi"] = val
        elif tag in ("TI", "T1"):
            current.setdefault("title", val)
        elif tag in ("AU", "A1"):
            current["authors"].append(val)
        elif tag in ("PY", "Y1"):
            m_yr = re.search(r"(\d{4})", val)
            if m_yr:
                current["year"] = int(m_yr.group(1))
        elif tag in ("JO", "JF", "T2"):
            current.setdefault("journal", val)
        elif tag == "VL":
            current["volume"] = val
        elif tag == "SP":
            current["sp"] = val
        elif tag == "EP":
            current["ep"] = val
        elif tag == "UR" and not current.get("doi") and "doi.org/" in val.lower():
            current["doi"] = val

    if current.get("doi") or current.get("title"):
        records.append(current)

    items: list[ParsedInputItem] = []
    for rec in records:
        raw_doi = str(rec.get("doi") or "")
        doi = canonicalize_doi_input(raw_doi).lower() if raw_doi else ""
        if doi and not DOI_RE.match(doi):
            doi = ""
        pages = rec.get("sp", "")
        if rec.get("ep"):
            pages = f"{pages}-{rec['ep']}" if pages else rec["ep"]
        title = str(rec.get("title") or "").strip()
        authors = ", ".join(rec.get("authors") or [])
        year = int(rec.get("year") or 0)
        journal = str(rec.get("journal") or "").strip()
        volume = str(rec.get("volume") or "").strip()

        if doi:
            items.append(
                ParsedInputItem(
                    raw=raw_doi,
                    kind="doi",
                    doi=doi,
                    title=title,
                    authors=authors,
                    year=year,
                    journal=journal,
                    volume=volume,
                    pages=pages,
                    source="ris",
                    confidence="high",
                )
            )
        elif title:
            items.append(
                ParsedInputItem(
                    raw=title,
                    kind="title",
                    doi=None,
                    title=title,
                    authors=authors,
                    year=year,
                    journal=journal,
                    volume=volume,
                    pages=pages,
                    source="ris",
                    confidence="unresolved",
                )
            )

    if items and resolve_missing_titles:
        for it in items:
            if not it.doi and it.title:
                res = lookup_title_to_doi(it.title, author=it.authors, year=it.year, cfg=cfg)
                if res.get("doi"):
                    it.doi = res["doi"]
                    it.kind = "doi"
                    it.confidence = res.get("confidence", "low")
                    it.source = str(res.get("source") or "B.2")
                else:
                    it.error = str(res.get("error") or "no_match")

    return items


def parse_text_or_csv_list(
    source: Path | str,
    *,
    is_csv: Optional[bool] = None,
) -> list[ParsedInputItem]:
    """Parse a .txt/.csv file or raw multi-line DOI/URL/ID/title list."""
    if isinstance(source, Path):
        text = source.read_text(encoding="utf-8-sig", errors="replace")
        if is_csv is None:
            is_csv = source.suffix.lower() == ".csv"
    elif isinstance(source, str) and "\n" not in source and len(source) < 1024 and Path(source).is_file():
        p = Path(source)
        text = p.read_text(encoding="utf-8-sig", errors="replace")
        if is_csv is None:
            is_csv = p.suffix.lower() == ".csv"
    else:
        text = str(source).lstrip("\ufeff")
        if is_csv is None:
            is_csv = False

    text = _normalize_step0_text(text)
    items: list[ParsedInputItem] = []

    if is_csv:
        reader = csv.DictReader(io.StringIO(text))
        if reader.fieldnames:
            lower_fields = {f.lower().strip(): f for f in reader.fieldnames if f}
            for row in reader:
                cand_val = ""
                for key in ("doi", "id", "identifier", "arxiv", "pmid", "url", "title"):
                    col = lower_fields.get(key)
                    if col and (row.get(col) or "").strip():
                        cand_val = str(row[col]).strip()
                        if key == "arxiv" and not cand_val.lower().startswith("arxiv:"):
                            cand_val = f"arXiv:{cand_val}"
                        elif key == "pmid" and not cand_val.lower().startswith("pmid:"):
                            cand_val = f"PMID:{cand_val}"
                        break
                if cand_val:
                    item = parse_identifier_token(cand_val)
                    title_col = lower_fields.get("title")
                    if title_col and row.get(title_col) and not item.title:
                        item.title = str(row[title_col]).strip()
                    items.append(item)
            if items:
                return items

    def _is_recognized_id_token(tok: str) -> bool:
        stripped_tok = tok.strip("{}<>()[]\"'.,;")
        return bool(
            looks_like_doi(tok)
            or ARXIV_PREFIX_RE.match(stripped_tok)
            or ARXIV_BARE_NEW_RE.match(stripped_tok)
            or PMID_PREFIX_RE.match(stripped_tok)
            or S2_PREFIX_RE.match(stripped_tok)
        )

    # Plain text / mixed delimiter parsing
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # Preserve single valid DOIs (including SICI DOIs containing `.CO;2-5`) intact
        if looks_like_doi(stripped):
            parts = [stripped]
        else:
            # If line contains multiple comma/semicolon/whitespace separated tokens that look like IDs
            parts = [p.strip() for p in _SEMICOLON_SPLIT_RE.split(stripped) if p.strip()]
        if len(parts) == 1 and "," in stripped:
            comma_parts = [p.strip() for p in stripped.split(",") if p.strip()]
            if len(comma_parts) >= 2 and all(_is_recognized_id_token(p) for p in comma_parts):
                parts = comma_parts
        if len(parts) == 1 and " " in stripped:
            ws_parts = [p.strip() for p in stripped.split() if p.strip()]
            if len(ws_parts) >= 2 and all(_is_recognized_id_token(p) for p in ws_parts):
                parts = ws_parts
        for part in parts:
            items.append(parse_identifier_token(part))

    return items


# ── Zotero & PDF helpers ──────────────────────────────────────────────────────

_ZOTERO_FILENAME_DOI_CACHE: dict[tuple[str, int, int], dict[str, str]] = {}


def _zotero_filename_doi_index(zdb: Path) -> dict[str, str]:
    """Build (and cache per DB mtime/size) ``{lowercase attachment basename -> DOI}``.

    Copies the Zotero DB to a read-only temp snapshot **once** instead of once per PDF.
    """
    try:
        st = zdb.stat()
        key = (str(zdb.resolve()), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return {}
    cached = _ZOTERO_FILENAME_DOI_CACHE.get(key)
    if cached is not None:
        return cached

    index: dict[str, str] = {}
    tmp_dir = Path(tempfile.mkdtemp(prefix="refdl_zot_"))
    tmp_db = tmp_dir / "zotero.sqlite"
    try:
        shutil.copy2(zdb, tmp_db)
        for suffix in ("-wal", "-shm"):
            side = Path(f"{zdb}{suffix}")
            if side.exists():
                shutil.copy2(side, Path(f"{tmp_db}{suffix}"))
        conn = sqlite3.connect(f"file:{tmp_db}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                """
                SELECT att.path, dv.value
                FROM itemAttachments att
                JOIN itemData id ON id.itemID = att.parentItemID
                JOIN fields f ON id.fieldID = f.fieldID
                JOIN itemDataValues dv ON id.valueID = dv.valueID
                WHERE f.fieldName = 'DOI' AND att.path IS NOT NULL
                """
            ).fetchall()
        finally:
            conn.close()
        for raw_path, doi_val in rows:
            name = re.split(r"[\\/:]", str(raw_path or ""))[-1].strip().lower()
            if name and doi_val and name not in index:
                index[name] = str(doi_val)
    except Exception:
        index = {}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    _ZOTERO_FILENAME_DOI_CACHE.clear()
    _ZOTERO_FILENAME_DOI_CACHE[key] = index
    return index


def resolve_doi_from_zotero(pdf_path: Path, zotero_db: Optional[Path]) -> str:
    """Lookup DOI for *pdf_path* (exact attachment basename) via a read-only Zotero snapshot."""
    if not zotero_db or not Path(zotero_db).exists():
        return ""
    index = _zotero_filename_doi_index(Path(zotero_db))
    doi = index.get(Path(pdf_path).name.lower(), "")
    return canonicalize_doi_input(doi) if doi else ""


def resolve_doi_from_pdf_text(pdf_path: Path) -> str:
    """Extract the first DOI from the first 3 pages of *pdf_path* using PyMuPDF."""
    try:
        import fitz  # PyMuPDF
    except ImportError:
        return ""
    try:
        with fitz.open(pdf_path) as doc:
            text = "".join(doc[i].get_text() for i in range(min(3, len(doc))))
        match = DOI_SEARCH_RE.search(_normalize_step0_text(text))
        return canonicalize_doi_input(match.group(0)) if match else ""
    except Exception:
        return ""


def read_zotero_collection(
    collection_name: str,
    db_path: Optional[Path] = None,
    storage_dir: Optional[Path] = None,
    *,
    cfg: Optional[Config] = None,
) -> list[ParsedInputItem]:
    """Read items from a Zotero collection (read-only temp snapshot)."""
    from ref_downloader.zotero.dedup import read_zotero_collection_items, resolve_zotero_base_dir

    eff_cfg = cfg or load_config()
    eff_db = Path(db_path or eff_cfg.zotero.db_path).expanduser() if (db_path or eff_cfg.zotero.db_path) else None
    eff_storage = (
        Path(storage_dir or eff_cfg.zotero.storage_dir).expanduser()
        if (storage_dir or eff_cfg.zotero.storage_dir)
        else None
    )
    if eff_db is None or not eff_db.exists():
        return []

    eff_base = resolve_zotero_base_dir(getattr(eff_cfg.zotero, "base_attachment_path", ""), eff_db)
    raw_items = read_zotero_collection_items(
        eff_db, eff_storage, collection_name, eff_base, auto_detect_base=False
    )
    out: list[ParsedInputItem] = []
    for it in raw_items:
        doi = canonicalize_doi_input(str(it.get("doi") or "")).lower()
        title = str(it.get("title") or "").strip()
        if doi and DOI_RE.match(doi):
            out.append(
                ParsedInputItem(
                    raw=doi,
                    kind="doi",
                    doi=doi,
                    title=title,
                    authors=str(it.get("authors") or ""),
                    year=int(it.get("year") or 0),
                    journal=str(it.get("journal") or ""),
                    source="zotero",
                    confidence="high",
                    metadata={"zotero_item_id": it.get("item_id"), "attachments": it.get("attachments", [])},
                )
            )
        elif title:
            out.append(
                ParsedInputItem(
                    raw=title,
                    kind="title",
                    doi=None,
                    title=title,
                    authors=str(it.get("authors") or ""),
                    year=int(it.get("year") or 0),
                    journal=str(it.get("journal") or ""),
                    source="zotero",
                    confidence="unresolved",
                    metadata={"zotero_item_id": it.get("item_id"), "attachments": it.get("attachments", [])},
                )
            )
    return out


def scan_pdf_directory(
    pdf_dir: Path,
    *,
    zotero_db: Optional[Path] = None,
    cfg: Optional[Config] = None,
) -> list[ParsedInputItem]:
    """Scan a directory of PDFs and extract DOIs via Zotero SQLite -> PyMuPDF text."""
    directory = Path(pdf_dir).expanduser()
    if not directory.is_dir():
        raise FileNotFoundError(f"PDF directory does not exist: {directory}")

    eff_cfg = cfg or load_config()
    eff_db = zotero_db or (Path(eff_cfg.zotero.db_path).expanduser() if eff_cfg.zotero.db_path else None)

    items: list[ParsedInputItem] = []
    for pdf_path in sorted(directory.glob("*.pdf")):
        doi = resolve_doi_from_zotero(pdf_path, eff_db) or resolve_doi_from_pdf_text(pdf_path)
        doi_clean = canonicalize_doi_input(doi).lower() if doi else ""
        if doi_clean and DOI_RE.match(doi_clean):
            items.append(
                ParsedInputItem(
                    raw=str(pdf_path),
                    kind="doi",
                    doi=doi_clean,
                    source="pdf",
                    confidence="high",
                    metadata={"pdf_path": str(pdf_path)},
                )
            )
        else:
            items.append(
                ParsedInputItem(
                    raw=str(pdf_path),
                    kind="unresolvable",
                    doi=None,
                    title=pdf_path.stem,
                    source="pdf",
                    confidence="unresolved",
                    error="pdf_doi_not_found",
                    metadata={"pdf_path": str(pdf_path)},
                )
            )
    return items


# ── Unified Mode A / Mode B Resolvers ─────────────────────────────────────────

def resolve_input(
    input_value: str,
    output_dir_arg: str = "",
    zotero_db: Optional[Path] = None,
) -> tuple[str, Path, str]:
    """Mode A backward-compatible resolver: ``(doi, output_dir, project_name)``."""
    raw = (input_value or "").strip()
    canonical = canonicalize_doi_input(raw)
    if canonical and DOI_RE.match(canonical):
        project_name = doi_to_project_name(canonical)
        output_dir = (
            Path(output_dir_arg).expanduser().resolve()
            if output_dir_arg
            else (Path.cwd() / f"{project_name}_refs")
        )
        return canonical, output_dir, project_name

    pdf_path = Path(raw).expanduser().resolve()
    if not pdf_path.exists() or pdf_path.suffix.lower() != ".pdf":
        raise SystemExit(
            f"ERROR: Input is neither a DOI nor an existing PDF path:\n  {raw}"
        )

    doi = resolve_doi_from_zotero(pdf_path, zotero_db) or resolve_doi_from_pdf_text(pdf_path)
    doi = canonicalize_doi_input(doi)
    if not doi or not DOI_RE.match(doi):
        raise SystemExit(
            "ERROR: Unable to resolve DOI automatically from the PDF.\n"
            "Please rerun with a DOI directly, or provide a PDF that exists in Zotero with DOI metadata."
        )

    project_name = doi_to_project_name(doi)
    output_dir = (
        Path(output_dir_arg).expanduser().resolve()
        if output_dir_arg
        else (pdf_path.parent / f"{pdf_path.stem}_refs")
    )
    return doi, output_dir, project_name


def _resolve_items_network(
    items: list[ParsedInputItem],
    *,
    cfg: Optional[Config] = None,
    resolve_titles: bool = True,
) -> list[ParsedInputItem]:
    """Run B.0 (arXiv/PMID/S2) and B.2 (title->DOI) resolution and deduplicate by canonical DOI."""
    resolved: list[ParsedInputItem] = []
    seen_dois: set[str] = set()

    for it in items:
        if it.kind == "arxiv":
            arxiv_id = str(it.metadata.get("arxiv_id") or "")
            if arxiv_id:
                it.doi = _resolve_arxiv_published_doi(arxiv_id, cfg=cfg)
                it.kind = "doi"
                it.confidence = "high"
        elif it.kind == "pmid":
            pmid = str(it.metadata.get("pmid") or "")
            doi, meta = resolve_pmid_to_doi(pmid, cfg=cfg)
            if doi:
                it.doi = doi
                it.kind = "doi"
                it.confidence = "high"
                it.title = it.title or meta.get("title", "")
                it.journal = it.journal or meta.get("journal", "")
                it.year = it.year or int(meta.get("year") or 0)
                it.authors = it.authors or meta.get("authors", "")
            else:
                it.confidence = "unresolved"
                it.error = "pmid_no_doi"
        elif it.kind == "s2":
            s2_id = str(it.metadata.get("s2_id") or "")
            doi, meta = resolve_s2_to_doi(s2_id, cfg=cfg)
            if doi:
                it.doi = doi
                it.kind = "doi"
                it.confidence = "high"
                it.title = it.title or meta.get("title", "")
                it.journal = it.journal or meta.get("journal", "")
                it.year = it.year or int(meta.get("year") or 0)
                it.authors = it.authors or meta.get("authors", "")
            else:
                it.confidence = "unresolved"
                it.error = str(meta.get("error") or "s2_no_doi")
        elif it.kind == "title" and not it.doi and resolve_titles:
            res = lookup_title_to_doi(it.title, author=it.authors, year=it.year, cfg=cfg)
            if res.get("doi"):
                it.doi = res["doi"]
                it.kind = "doi"
                it.confidence = str(res.get("confidence") or "low")
                it.source = str(res.get("source") or "B.2")
                it.metadata["matched_title"] = res.get("matched_title", "")
                it.year = it.year or int(res.get("year") or 0)
            else:
                it.confidence = "unresolved"
                it.error = str(res.get("error") or "no_match")

        if it.doi:
            norm = normalize_doi(it.doi)
            if norm in seen_dois:
                continue
            seen_dois.add(norm)
            it.doi = norm
        resolved.append(it)

    return resolved


def build_refs_raw_payload(
    items: list[ParsedInputItem],
    *,
    parent_doi: str = "",
    parent_title: str = "Custom batch",
    start_id: int = 1,
    include_low_confidence: bool = False,
) -> dict[str, Any]:
    """Convert resolved Mode B ParsedInputItems into standard ``refs_raw.json`` payload."""
    accepted: list[ParsedInputItem] = []
    for it in items:
        if not it.doi:
            continue
        if it.confidence == "low" and not include_low_confidence:
            continue
        if it.confidence == "unresolved":
            continue
        accepted.append(it)

    refs: list[dict[str, Any]] = []
    for idx, it in enumerate(accepted, start=start_id):
        refs.append(
            {
                "id": idx,
                "doi": it.doi,
                "key": "",
                "unstructured": it.title or it.raw,
                "author": it.authors,
                "year": str(it.year or ""),
                "journal": it.journal,
                "volume": it.volume,
                "first_page": it.pages,
                "source": it.source,
                "confidence": it.confidence,
            }
        )

    with_doi = sum(1 for r in refs if r.get("doi"))
    return {
        "parent_doi": parent_doi,
        "parent_title": parent_title,
        "extracted_at": datetime.now().isoformat(timespec="seconds"),
        "total": len(refs),
        "with_doi": with_doi,
        "without_doi": len(refs) - with_doi,
        "references": refs,
    }


def load_project_raw(raw_path: Path) -> Optional[dict[str, Any]]:
    if raw_path.is_file():
        return json.loads(raw_path.read_text(encoding="utf-8"))
    if any(raw_path.with_name(name).exists() for name in (
        "refs_validated.json", "run_state.sqlite", "download_report.csv"
    )):
        raise ValueError("This project has existing results but no refs_raw.json. Choose a new output directory.")
    return None


def ensure_project_input_compatible(
    existing_raw: dict[str, Any], incoming_raw: dict[str, Any]
) -> None:
    """Preserve the paper assigned to each existing reference ID on reruns."""

    def ref_identity(ref: dict[str, Any]) -> tuple[str, ...]:
        doi = normalize_doi(str(ref.get("doi") or ""))
        if doi:
            return (str(ref["id"]), doi)
        return (
            str(ref["id"]),
            "",
            *(str(ref.get(key) or "") for key in (
                "key", "unstructured", "author", "year", "journal", "volume", "first_page",
            )),
        )

    previous_parent = normalize_doi(str(existing_raw.get("parent_doi") or ""))
    incoming_parent = normalize_doi(str(incoming_raw.get("parent_doi") or ""))
    previous_refs = existing_raw.get("references", [])
    incoming_refs = incoming_raw.get("references", [])
    different_pdf_mode = not previous_parent and (("sources" in existing_raw) != ("sources" in incoming_raw))
    if (
        previous_parent != incoming_parent
        or different_pdf_mode
        or len(incoming_refs) < len(previous_refs)
        or any(
            ref_identity(previous) != ref_identity(incoming)
            for previous, incoming in zip(previous_refs, incoming_refs)
        )
    ):
        raise ValueError("Input differs from the existing project's references. Choose a new output directory.")


def resolve_batch_inputs(
    input_value: Optional[str] = None,
    *,
    zotero_collection: str = "",
    pdf_dir: Optional[Path] = None,
    mode: str = "auto",
    single: bool = False,
    resolve_network: bool = True,
    cfg: Optional[Config] = None,
) -> dict[str, Any]:
    """Unified Mode A / Mode B entry point for CLI and GUI.

    Returns a dict with ``mode`` (``"a"`` or ``"b"``), ``parent_doi``, ``pdf_path``,
    ``project_name``, ``items`` (list of ``ParsedInputItem``), and ``refs_raw`` (for Mode B).
    """
    eff_cfg = cfg or load_config()
    eff_mode = (mode or "auto").strip().lower()

    if zotero_collection:
        items = read_zotero_collection(zotero_collection, cfg=eff_cfg)
        if resolve_network:
            items = _resolve_items_network(items, cfg=eff_cfg)
        proj = re.sub(r'[<>:"/\\|?*\s]+', "_", zotero_collection).strip("_") or "zotero_collection"
        return {
            "mode": "b",
            "parent_doi": "",
            "pdf_path": None,
            "project_name": proj,
            "items": items,
            "refs_raw": build_refs_raw_payload(items, parent_title=f"Zotero collection — {zotero_collection}"),
        }

    if pdf_dir is not None:
        items = scan_pdf_directory(Path(pdf_dir), cfg=eff_cfg)
        if resolve_network:
            items = _resolve_items_network(items, cfg=eff_cfg)
        proj = Path(pdf_dir).name or "pdf_batch"
        return {
            "mode": "b",
            "parent_doi": "",
            "pdf_path": None,
            "project_name": proj,
            "items": items,
            "refs_raw": build_refs_raw_payload(items, parent_title=f"PDF directory — {proj}"),
        }

    raw = (input_value or "").strip()
    if not raw:
        raise ValueError("No input, --zotero-collection, or --pdf-dir provided")

    p = Path(raw).expanduser() if ("\n" not in raw and len(raw) < 1024) else None
    if p is not None and p.is_file():
        suffix = p.suffix.lower()
        if suffix == ".bib":
            items = parse_bibtex_file(p, resolve_missing_titles=resolve_network, cfg=eff_cfg)
            if resolve_network:
                items = _resolve_items_network(items, cfg=eff_cfg, resolve_titles=False)
            return {
                "mode": "b",
                "parent_doi": "",
                "pdf_path": None,
                "project_name": p.stem,
                "items": items,
                "refs_raw": build_refs_raw_payload(items, parent_title=f"BibTeX — {p.name}"),
            }
        if suffix == ".ris":
            items = parse_ris_file(p, resolve_missing_titles=resolve_network, cfg=eff_cfg)
            if resolve_network:
                items = _resolve_items_network(items, cfg=eff_cfg, resolve_titles=False)
            return {
                "mode": "b",
                "parent_doi": "",
                "pdf_path": None,
                "project_name": p.stem,
                "items": items,
                "refs_raw": build_refs_raw_payload(items, parent_title=f"RIS — {p.name}"),
            }
        if suffix in (".txt", ".csv"):
            items = parse_text_or_csv_list(p)
            if resolve_network:
                items = _resolve_items_network(items, cfg=eff_cfg)
            return {
                "mode": "b",
                "parent_doi": "",
                "pdf_path": None,
                "project_name": p.stem,
                "items": items,
                "refs_raw": build_refs_raw_payload(items, parent_title=f"Batch list — {p.name}"),
            }
        if suffix == ".pdf":
            zdb = Path(eff_cfg.zotero.db_path).expanduser() if eff_cfg.zotero.db_path else None
            doi = resolve_doi_from_zotero(p, zdb) or resolve_doi_from_pdf_text(p)
            doi = canonicalize_doi_input(doi)
            if eff_mode == "b" or single:
                items = [
                    ParsedInputItem(
                        raw=str(p),
                        kind="doi" if doi else "unresolvable",
                        doi=doi.lower() if doi else None,
                        source="pdf",
                        confidence="high" if doi else "unresolved",
                        error="" if doi else "pdf_doi_not_found",
                    )
                ]
                return {
                    "mode": "b",
                    "parent_doi": "",
                    "pdf_path": p.resolve(),
                    "project_name": p.stem,
                    "items": items,
                    "refs_raw": build_refs_raw_payload(items, parent_title=f"Single PDF — {p.name}"),
                }
            return {
                "mode": "a",
                "parent_doi": doi,
                "pdf_path": p.resolve(),
                "project_name": doi_to_project_name(doi) if doi else p.stem,
                "items": [],
                "refs_raw": None,
            }

    # Multi-line or multi-token inline string -> Mode B
    norm_raw = _normalize_step0_text(raw)
    multi_comma_ids = (
        "," in norm_raw
        and len([c for c in norm_raw.split(",") if c.strip()]) >= 2
        and all(
            looks_like_doi(c.strip())
            or ARXIV_PREFIX_RE.match(c.strip())
            or PMID_PREFIX_RE.match(c.strip())
            or S2_PREFIX_RE.match(c.strip())
            for c in norm_raw.split(",")
            if c.strip()
        )
    )
    if (
        "\n" in raw
        or (";" in norm_raw and not looks_like_doi(norm_raw) and len([p for p in _SEMICOLON_SPLIT_RE.split(norm_raw) if p.strip()]) >= 2)
        or multi_comma_ids
        or (
            len(raw.split()) > 1
            and (
                len(DOI_SEARCH_RE.findall(norm_raw)) >= 2
                or any(tok in norm_raw.lower() for tok in ("arxiv:", "pmid:", "s2:", "corpusid:"))
            )
        )
    ):
        items = parse_text_or_csv_list(raw, is_csv=False)
        if resolve_network:
            items = _resolve_items_network(items, cfg=eff_cfg)
        return {
            "mode": "b",
            "parent_doi": "",
            "pdf_path": None,
            "project_name": f"custom_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
            "items": items,
            "refs_raw": build_refs_raw_payload(items, parent_title="Custom batch"),
        }

    # Single token
    tok = parse_identifier_token(raw)
    if eff_mode == "b" or single or tok.kind in ("arxiv", "pmid", "s2"):
        items = [tok]
        if resolve_network:
            items = _resolve_items_network(items, cfg=eff_cfg)
        proj = doi_to_project_name(items[0].doi) if items and items[0].doi else f"custom_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        return {
            "mode": "b",
            "parent_doi": "",
            "pdf_path": None,
            "project_name": proj,
            "items": items,
            "refs_raw": build_refs_raw_payload(items, parent_title=f"Custom single — {raw}"),
        }

    if tok.kind == "doi" and tok.doi:
        return {
            "mode": "a",
            "parent_doi": tok.doi,
            "pdf_path": None,
            "project_name": doi_to_project_name(tok.doi),
            "items": [],
            "refs_raw": None,
        }

    # Ambiguous text query -> Mode B.3 discovery if resolve_network else title item
    if eff_mode == "b" or tok.kind == "title":
        items = discover_papers(raw, cfg=eff_cfg) if resolve_network else [tok]
        return {
            "mode": "b",
            "parent_doi": "",
            "pdf_path": None,
            "project_name": f"query_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
            "items": items,
            "refs_raw": build_refs_raw_payload(items, parent_title=f"Discovery — {raw}"),
        }

    raise ValueError(f"Unable to parse input: {raw}")


__all__ = [
    "ParsedInputItem",
    "build_refs_raw_payload",
    "canonicalize_doi_input",
    "discover_papers",
    "doi_to_project_name",
    "ensure_project_input_compatible",
    "load_project_raw",
    "looks_like_doi",
    "lookup_title_to_doi",
    "parse_bibtex_file",
    "parse_identifier_token",
    "parse_ris_file",
    "parse_text_or_csv_list",
    "read_zotero_collection",
    "resolve_batch_inputs",
    "resolve_doi_from_pdf_text",
    "resolve_doi_from_zotero",
    "resolve_input",
    "resolve_pmid_to_doi",
    "resolve_s2_to_doi",
    "scan_pdf_directory",
]
