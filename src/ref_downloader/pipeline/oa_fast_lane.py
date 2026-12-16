"""Zero-browser Open Access (OA) fast lane with 5-tier discovery and PyMuPDF p1/p2 verification."""

from __future__ import annotations

import asyncio
import hashlib
import re
import tarfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

from rapidfuzz import fuzz

from ref_downloader.config import PLACEHOLDER_MAILTO, Config, load_config, user_agent_from
from ref_downloader.models import canonicalize_doi_input, normalize_doi
from ref_downloader.network import make_async_httpx_client, make_httpx_client
from ref_downloader.publishers.registry import normalize_journal_name
from ref_downloader.state import (
    STATUS_ALREADY_EXISTS,
    STATUS_DOWNLOADED,
    cleanup_part_file,
    finalize_part_file,
    find_existing_main_pdf,
    part_path_for,
    ref_output_paths,
)

OPENALEX_WORKS_API = "https://api.openalex.org/works"
UNPAYWALL_API = "https://api.unpaywall.org/v2"
S2_BATCH_API = "https://api.semanticscholar.org/graph/v1/paper/batch"
EPMC_RENDER_API = "https://europepmc.org/backend/ptpmcrender.fcgi"
PMC_OA_FCGI = "https://www.ncbi.nlm.nih.gov/pmc/utils/oa/oa.fcgi"

PROMO_OR_CHALLENGE_MARKERS: tuple[str, ...] = (
    "wileychem",
    "微信公众号",
    "扫描二维码",
    "wechat",
    "请稍候",
    "请稍后",
    "稍候",
)

SI_HEADER_LINE_RE = re.compile(
    r"^(?:supporting\s+information|supplementary\s+(?:information|material|data|files?))\b",
    re.IGNORECASE | re.MULTILINE,
)


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def looks_like_valid_pdf_file(
    path: Path,
    stage: str = "main",
    *,
    main_pdf_path: Optional[Path] = None,
) -> tuple[bool, str]:
    """Validate PDF magic bytes, EOF marker, promo/loading traps, PyMuPDF integrity, and SI dedup."""
    if not path.exists():
        return False, "file_missing"

    size = path.stat().st_size
    if size < 5000:
        return False, "too_small"

    with open(path, "rb") as f:
        head = f.read(4096)
        tail_size = min(4096, size)
        f.seek(max(size - tail_size, 0))
        tail = f.read(tail_size)

    if b"%PDF-" not in head[:64]:
        return False, "missing_pdf_header"
    if b"%%EOF" not in tail:
        return False, "missing_eof"

    decoded = head.decode("utf-8", errors="ignore").lower()
    if "<html" in decoded or "<!doctype" in decoded:
        return False, "html_instead_of_pdf"

    if stage == "si" and main_pdf_path is not None and main_pdf_path.exists():
        try:
            if main_pdf_path.stat().st_size == size and _file_sha256(path) == _file_sha256(main_pdf_path):
                return False, "duplicate_of_main_pdf"
        except Exception:
            pass

    if stage != "si":
        upper_head = head.upper()
        if b"SUPPLEMENT" in upper_head and size < 300 * 1024:
            return False, "supplementary_detected"

        sibling_si = path.with_name(f"{path.stem}_SI.pdf")
        try:
            if sibling_si.exists() and sibling_si.stat().st_size == size:
                if _file_sha256(path) == _file_sha256(sibling_si):
                    return False, "duplicate_of_si_pdf"
        except Exception:
            pass

    try:
        import fitz  # PyMuPDF

        with fitz.open(path) as doc:
            page_count = doc.page_count
            if page_count <= 0:
                return False, "empty_pdf_pages"
            p1_raw = doc[0].get_text("text") or ""
            p2_raw = (doc[1].get_text("text") or "") if page_count > 1 else ""
    except ImportError:
        page_count = 0
        p1_raw = ""
        p2_raw = ""
    except Exception:
        return False, "corrupt_pdf_document"

    if stage != "si" and page_count > 0:
        p1_lower = p1_raw.lower()
        for marker in PROMO_OR_CHALLENGE_MARKERS:
            if marker in p1_lower or marker in p1_raw:
                return False, "promo_or_stub_pdf"

        if page_count == 1 and size < 250 * 1024:
            has_article_signals = any(
                tok in p1_lower
                for tok in ("abstract", "introduction", "references", "doi:", "10.")
            )
            if not has_article_signals:
                return False, "promo_or_stub_pdf"

        p1_head = p1_raw[:1200]
        p1_head_lower = p1_head.lower()
        p1_meta_lower = p1_raw[:2500].lower()
        is_acs_main_badge = (
            ("article recommendations" in p1_meta_lower and "read online" in p1_meta_lower)
            or ("cite this:" in p1_meta_lower and "abstract:" in p1_meta_lower)
        )
        if not is_acs_main_badge:
            if (
                "supporting information for" in p1_head_lower
                or "supplementary information for" in p1_head_lower
                or "supplementary material for" in p1_head_lower
                or SI_HEADER_LINE_RE.search(p1_head)
            ):
                return False, "si_captured_as_main"
            if len(p1_raw.strip()) < 40 and p2_raw and SI_HEADER_LINE_RE.search(p2_raw[:1000]):
                return False, "si_captured_as_main"

    return True, "ok"


def verify_pdf_matches_ref(pdf_path: Path, ref: dict[str, Any]) -> tuple[bool, str]:
    """Verify page 1/2 text against ref DOI or title (RapidFuzz token_set_ratio >= 65%)."""
    ref_doi = normalize_doi(str(ref.get("doi") or ""))
    ref_title = str(ref.get("title") or "").strip()
    if not ref_doi and not ref_title:
        return True, "no_ref_metadata"

    try:
        import fitz  # PyMuPDF

        with fitz.open(pdf_path) as doc:
            if doc.page_count <= 0:
                return False, "empty_pdf_pages"
            pages_text = " ".join(
                (doc[i].get_text("text") or "") for i in range(min(2, doc.page_count))
            )
    except ImportError:
        return True, "fitz_unavailable"
    except Exception:
        return False, "corrupt_pdf_document"

    cleaned = re.sub(r"\s+", " ", pages_text).strip()
    if not cleaned:
        # Image-only scanned PDF without OCR text layer
        return True, "no_extractable_text"

    lowered = cleaned.lower()
    if ref_doi and ref_doi in lowered:
        return True, "doi_match"

    if ref_title:
        norm_title = re.sub(r"[^\w\s]", " ", ref_title.lower()).strip()
        norm_page = re.sub(r"[^\w\s]", " ", lowered).strip()
        score = fuzz.token_set_ratio(norm_title, norm_page)
        if score >= 65.0:
            return True, f"title_fuzzy_match ({score:.1f})"
        return False, f"pdf_metadata_mismatch (score={score:.1f})"

    return False, "pdf_doi_mismatch"


def deterministic_oa_urls(ref: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Tier 0 (0 API calls): deterministic OA PDF URLs.

    Returns list of ``(url, oa_source, oa_version)``.
    """
    doi = canonicalize_doi_input(str(ref.get("doi") or ""))
    if not doi or "/" not in doi:
        return []

    prefix, suffix = doi.split("/", 1)
    prefix = prefix.lower()
    journal_norm = normalize_journal_name(str(ref.get("journal") or ""))
    pub = str(ref.get("publisher") or "").lower()
    out: list[tuple[str, str, str]] = []

    # arXiv
    if prefix == "10.48550" and suffix.lower().startswith("arxiv."):
        arxiv_id = suffix[6:]
        out.append((f"https://arxiv.org/pdf/{arxiv_id}.pdf", "tier0:arxiv", "submittedVersion"))
        out.append((f"https://arxiv.org/pdf/{arxiv_id}", "tier0:arxiv", "submittedVersion"))

    # bioRxiv / medRxiv
    if prefix == "10.1101":
        out.append((f"https://www.biorxiv.org/content/{doi}v1.full.pdf", "tier0:biorxiv", "submittedVersion"))
        out.append((f"https://www.biorxiv.org/content/{doi}.full.pdf", "tier0:biorxiv", "submittedVersion"))
        out.append((f"https://www.medrxiv.org/content/{doi}v1.full.pdf", "tier0:medrxiv", "submittedVersion"))

    # ChemRxiv (10.26434): asset PDF URLs require item/asset IDs; let Tiers 1-4 or browser resolve them.

    # Beilstein Journals (10.3762/bjoc.<vol>.<art> -> 1860-5397-<vol>-<art>.pdf,
    #                     10.3762/bjnano.<vol>.<art> -> 2190-4286-<vol>-<art>.pdf)
    if prefix == "10.3762":
        suf_lower = suffix.lower()
        if suf_lower.startswith("bjoc."):
            code, issn = "bjoc", "1860-5397"
        elif suf_lower.startswith("bjnano."):
            code, issn = "bjnano", "2190-4286"
        elif "organic" in journal_norm:
            code, issn = "bjoc", "1860-5397"
        else:
            code, issn = "bjnano", "2190-4286"
        parts = suffix.split(".")
        if len(parts) >= 3 and parts[-2].isdigit() and parts[-1].isdigit():
            out.append(
                (
                    f"https://www.beilstein-journals.org/{code}/content/pdf/{issn}-{parts[-2]}-{parts[-1]}.pdf",
                    "tier0:beilstein",
                    "publishedVersion",
                )
            )
        out.append((f"https://www.beilstein-journals.org/{code}/content/pdf/{doi}.pdf", "tier0:beilstein", "publishedVersion"))
        art_id = parts[-1] if parts else ""
        if art_id:
            out.append((f"https://www.beilstein-journals.org/{code}/articles/{art_id}/pdf", "tier0:beilstein", "publishedVersion"))

    # PLOS
    if prefix == "10.1371":
        suf_lower = suffix.lower()
        plos_slug_map = (
            ("pbio", "plosbiology"),
            ("pgen", "plosgenetics"),
            ("pmed", "plosmedicine"),
            ("pcbi", "ploscompbiol"),
            ("ppat", "plospathogens"),
            ("pntd", "plosntds"),
            ("pclm", "climate"),
            ("pgph", "globalpublichealth"),
            ("pstr", "sustainabilitytransformation"),
            ("pwat", "water"),
            ("pdig", "digitalhealth"),
            ("pmen", "mentalhealth"),
            ("pcsy", "complexsystems"),
        )
        journal_slug = "plosone"
        for marker, slug in plos_slug_map:
            if marker in suf_lower:
                journal_slug = slug
                break
        out.append((f"https://journals.plos.org/{journal_slug}/article/file?id={doi}&type=printable", "tier0:plos", "publishedVersion"))

    # MDPI
    if prefix == "10.3390":
        out.append((f"https://www.mdpi.com/{doi}/pdf", "tier0:mdpi", "publishedVersion"))

    # Frontiers
    if prefix == "10.3389":
        out.append((f"https://www.frontiersin.org/articles/{doi}/pdf", "tier0:frontiers", "publishedVersion"))

    # eLife
    if prefix == "10.7554":
        m = re.search(r"eLife\.(\d+)", suffix, re.IGNORECASE)
        if m:
            eid = m.group(1)
            out.append((f"https://elifesciences.org/articles/{eid}.pdf", "tier0:elife", "publishedVersion"))

    # Gold OA journals (Nature Communications / Scientific Reports / Communications *, BMC, Science Advances)
    if prefix == "10.1038" and (
        journal_norm in ("nature communications", "scientific reports")
        or journal_norm.startswith("communications ")
        or suffix.lower().startswith(("s41467-", "s41598-", "s42003-", "s42004-", "s42005-", "s43246-", "s43247-"))
    ):
        out.append((f"https://www.nature.com/articles/{suffix}.pdf", "tier0:gold_oa", "publishedVersion"))
    if prefix == "10.1186" or pub == "bmc":
        out.append((f"https://link.springer.com/content/pdf/{doi}.pdf", "tier0:bmc", "publishedVersion"))
    if prefix == "10.1126" and ("sciadv" in suffix.lower() or journal_norm == "science advances"):
        out.append((f"https://www.science.org/doi/pdf/{doi}?download=true", "tier0:gold_oa", "publishedVersion"))

    return out


def _enrich_openalex_batch(refs_by_doi: dict[str, dict[str, Any]], cfg: Config, ua: str) -> None:
    dois = [d for d, r in refs_by_doi.items() if not r.get("oa_pdf_url")]
    if not dois:
        return
    for i in range(0, len(dois), 50):
        chunk = dois[i : i + 50]
        filt = "|".join(f"https://doi.org/{d}" for d in chunk)
        url = f"{OPENALEX_WORKS_API}?filter=doi:{quote(filt, safe='/:|')}&per-page=50"
        try:
            with make_httpx_client(url, cfg, headers={"User-Agent": ua}) as client:
                resp = client.get(url)
                if resp.status_code != 200:
                    continue
                for w in resp.json().get("results", []) or []:
                    w_doi = normalize_doi(str(w.get("doi") or ""))
                    ref = refs_by_doi.get(w_doi)
                    if not ref:
                        continue
                    best = w.get("best_oa_location") or {}
                    oa_info = w.get("open_access") or {}
                    pdf_url = best.get("pdf_url") or None
                    version = best.get("version") or None
                    if not pdf_url and oa_info.get("is_oa") and oa_info.get("oa_url"):
                        cand = str(oa_info["oa_url"])
                        if cand.lower().endswith(".pdf") or "/pdf" in cand.lower():
                            pdf_url = cand
                    if pdf_url:
                        if version == "acceptedVersion" and not cfg.oa.allow_accepted_version:
                            pass
                        else:
                            ref["oa_pdf_url"] = pdf_url
                            ref["oa_source"] = "tier1:openalex"
                            ref["oa_version"] = version or "publishedVersion"
                    pmcid_raw = str((w.get("ids") or {}).get("pmcid") or "").strip()
                    if pmcid_raw and not ref.get("pmcid"):
                        ref["pmcid"] = pmcid_raw.rstrip("/").split("/")[-1]
        except Exception:
            continue


def _enrich_unpaywall_single(ref: dict[str, Any], cfg: Config, ua: str) -> None:
    doi = canonicalize_doi_input(str(ref.get("doi") or ""))
    if not doi or ref.get("oa_pdf_url"):
        return
    mailto = (cfg.crossref.mailto or "").strip() or PLACEHOLDER_MAILTO
    url = f"{UNPAYWALL_API}/{quote(doi, safe='')}?email={quote(mailto)}"
    try:
        with make_httpx_client(url, cfg, headers={"User-Agent": ua}) as client:
            resp = client.get(url)
            if resp.status_code != 200:
                return
            data = resp.json() or {}
    except Exception:
        return

    locations: list[dict[str, Any]] = []
    if isinstance(data.get("best_oa_location"), dict):
        locations.append(data["best_oa_location"])
    for loc in data.get("oa_locations") or []:
        if isinstance(loc, dict) and loc not in locations:
            locations.append(loc)

    # Prefer publishedVersion, optional acceptedVersion
    published = [l for l in locations if l.get("url_for_pdf") and l.get("version") == "publishedVersion"]
    others = [l for l in locations if l.get("url_for_pdf") and l.get("version") != "publishedVersion"]
    for loc in published + others:
        ver = str(loc.get("version") or "publishedVersion")
        if ver == "acceptedVersion" and not cfg.oa.allow_accepted_version:
            continue
        if ver == "submittedVersion" and not cfg.oa.allow_accepted_version:
            continue
        ref["oa_pdf_url"] = str(loc["url_for_pdf"])
        ref["oa_source"] = "tier2:unpaywall"
        ref["oa_version"] = ver
        return


def _enrich_s2_batch(refs_by_doi: dict[str, dict[str, Any]], cfg: Config, ua: str) -> None:
    missing = [d for d, r in refs_by_doi.items() if not r.get("oa_pdf_url")]
    if not missing:
        return
    for i in range(0, len(missing), 100):
        chunk = missing[i : i + 100]
        ids = [f"DOI:{d}" for d in chunk]
        url = f"{S2_BATCH_API}?fields=externalIds,openAccessPdf"
        try:
            with make_httpx_client(url, cfg, headers={"User-Agent": ua}) as client:
                resp = client.post(url, json={"ids": ids})
                if resp.status_code != 200:
                    continue
                rows = resp.json() or []
                for idx, item in enumerate(rows):
                    if not isinstance(item, dict):
                        continue
                    oa_pdf = item.get("openAccessPdf") or {}
                    pdf_url = oa_pdf.get("url")
                    if not pdf_url:
                        continue
                    doi_key = chunk[idx]
                    ref = refs_by_doi.get(doi_key)
                    if ref and not ref.get("oa_pdf_url"):
                        ref["oa_pdf_url"] = str(pdf_url)
                        ref["oa_source"] = "tier4:semanticscholar"
                        ref["oa_version"] = "unknown"
        except Exception:
            continue


def enrich_oa_metadata(
    refs: list[dict[str, Any]],
    *,
    cfg: Optional[Config] = None,
) -> list[dict[str, Any]]:
    """Populate ``oa_pdf_url``, ``oa_source``, ``oa_version``, ``pmcid`` across Tiers 0-4."""
    eff_cfg = cfg or load_config()
    if not eff_cfg.oa.enabled:
        return refs
    ua = user_agent_from(eff_cfg)

    refs_by_doi: dict[str, dict[str, Any]] = {}
    for ref in refs:
        if ref.get("status") not in ("verified", "pending", None, ""):
            continue
        doi = normalize_doi(str(ref.get("doi") or ""))
        if not doi:
            continue
        refs_by_doi[doi] = ref

        # Tier 0
        if not ref.get("oa_pdf_url"):
            t0 = deterministic_oa_urls(ref)
            if t0:
                ref["oa_pdf_url"] = t0[0][0]
                ref["oa_source"] = t0[0][1]
                ref["oa_version"] = t0[0][2]

    # Tier 1: OpenAlex batch
    _enrich_openalex_batch(refs_by_doi, eff_cfg, ua)

    # Tier 2: Unpaywall for remaining
    for ref in refs_by_doi.values():
        if not ref.get("oa_pdf_url"):
            _enrich_unpaywall_single(ref, eff_cfg, ua)

    # Tier 3: Europe PMC URL assignment when pmcid exists
    for ref in refs_by_doi.values():
        if not ref.get("oa_pdf_url") and ref.get("pmcid"):
            pmcid = str(ref["pmcid"]).strip()
            ref["oa_pdf_url"] = f"{EPMC_RENDER_API}?accid={quote(pmcid)}&blobtype=pdf"
            ref["oa_source"] = "tier3:epmc"
            ref["oa_version"] = "publishedVersion"

    # Tier 4: Semantic Scholar batch + Crossref TDM fallback
    _enrich_s2_batch(refs_by_doi, eff_cfg, ua)
    for ref in refs_by_doi.values():
        if not ref.get("oa_pdf_url") and ref.get("crossref_tdm_urls"):
            ref["oa_pdf_url"] = str(ref["crossref_tdm_urls"][0])
            ref["oa_source"] = "tier4:crossref_tdm"
            ref["oa_version"] = "publishedVersion"

    return refs


def _build_candidate_oa_urls(ref: dict[str, Any], cfg: Config) -> list[tuple[str, str, str]]:
    """Build ordered unique ``(url, oa_source, oa_version)`` candidates for *ref*."""
    candidates: list[tuple[str, str, str]] = []
    seen_urls: set[str] = set()

    def _add(url: Optional[str], src: str, ver: str) -> None:
        if not url or url in seen_urls:
            return
        seen_urls.add(url)
        candidates.append((url, src, ver))

    for url, src, ver in deterministic_oa_urls(ref):
        _add(url, src, ver)

    if ref.get("oa_pdf_url"):
        _add(
            str(ref["oa_pdf_url"]),
            str(ref.get("oa_source") or "oa_api"),
            str(ref.get("oa_version") or "publishedVersion"),
        )

    if ref.get("pmcid"):
        pmcid = str(ref["pmcid"]).strip()
        _add(f"{EPMC_RENDER_API}?accid={quote(pmcid)}&blobtype=pdf", "tier3:epmc", "publishedVersion")

    for tdm in ref.get("crossref_tdm_urls") or []:
        _add(str(tdm), "tier4:crossref_tdm", "publishedVersion")

    return candidates


async def _download_to_part_and_verify(
    url: str,
    dest_path: Path,
    ref: dict[str, Any],
    cfg: Config,
    ua: str,
) -> tuple[bool, str]:
    part_path = part_path_for(dest_path)
    part_path.parent.mkdir(parents=True, exist_ok=True)
    cleanup_part_file(part_path)

    headers = {
        "User-Agent": ua,
        "Accept": "application/pdf,application/octet-stream;q=0.9,*/*;q=0.8",
    }

    try:
        async with make_async_httpx_client(url, cfg, headers=headers) as client:
            resp = await client.get(url)
            if resp.status_code != 200:
                return False, f"http_{resp.status_code}"
            content = resp.content
            if not content or len(content) < 5000:
                return False, "too_small"
            with open(part_path, "wb") as f:
                f.write(content)
                f.flush()
    except Exception as exc:
        cleanup_part_file(part_path)
        return False, f"request_error:{type(exc).__name__}"

    ok_pdf, pdf_reason = looks_like_valid_pdf_file(part_path, stage="main")
    if not ok_pdf:
        cleanup_part_file(part_path)
        return False, pdf_reason

    if cfg.oa.verify_pdf_metadata:
        ok_meta, meta_reason = verify_pdf_matches_ref(part_path, ref)
        if not ok_meta:
            cleanup_part_file(part_path)
            return False, meta_reason

    finalize_part_file(part_path, dest_path)
    return True, "ok"


async def _try_fetch_pmc_si_archive(
    pmcid: str,
    si_base_path: Path,
    main_pdf_path: Optional[Path],
    cfg: Config,
    ua: str,
) -> list[Path]:
    """Check PMC OA service for supplemental files/archives when *pmcid* exists."""
    if not pmcid:
        return []
    fcgi_url = f"{PMC_OA_FCGI}?id={quote(pmcid)}"
    saved_si: list[Path] = []
    try:
        async with make_async_httpx_client(fcgi_url, cfg, headers={"User-Agent": ua}) as client:
            resp = await client.get(fcgi_url)
            if resp.status_code != 200:
                return []
            root = ET.fromstring(resp.text)
    except Exception:
        return []

    archive_url = ""
    for link in root.findall(".//link"):
        href = str(link.attrib.get("href") or "")
        fmt = str(link.attrib.get("format") or "").lower()
        if href.startswith("http") and fmt in ("tgz", "tar.gz", "zip"):
            archive_url = href
            break
    if not archive_url:
        return []

    tmp_arch = si_base_path.with_name(f".{si_base_path.name}_pmc_arch.part")
    tmp_arch.parent.mkdir(parents=True, exist_ok=True)
    try:
        async with make_async_httpx_client(archive_url, cfg, headers={"User-Agent": ua}) as client:
            r = await client.get(archive_url)
            if r.status_code != 200 or not r.content:
                return []
            tmp_arch.write_bytes(r.content)

        si_idx = 0
        if archive_url.lower().endswith(".zip"):
            with zipfile.ZipFile(tmp_arch, "r") as zf:
                for member in zf.namelist():
                    lower = member.lower()
                    if any(tok in lower for tok in ("supp", "mmc", "_si", "appendix")) and not lower.endswith("/"):
                        ext = Path(member).suffix or ".pdf"
                        si_idx += 1
                        dest = si_base_path.with_name(
                            f"{si_base_path.name}{ext}" if si_idx == 1 else f"{si_base_path.name}_{si_idx}{ext}"
                        )
                        part = part_path_for(dest)
                        part.write_bytes(zf.read(member))
                        if ext.lower() == ".pdf":
                            ok, _ = looks_like_valid_pdf_file(part, stage="si", main_pdf_path=main_pdf_path)
                            if not ok:
                                cleanup_part_file(part)
                                si_idx -= 1
                                continue
                        finalize_part_file(part, dest)
                        saved_si.append(dest)
        else:
            with tarfile.open(tmp_arch, "r:*") as tf:
                for member in tf.getmembers():
                    if not member.isfile():
                        continue
                    lower = member.name.lower()
                    if any(tok in lower for tok in ("supp", "mmc", "_si", "appendix")):
                        fobj = tf.extractfile(member)
                        if fobj is None:
                            continue
                        ext = Path(member.name).suffix or ".pdf"
                        si_idx += 1
                        dest = si_base_path.with_name(
                            f"{si_base_path.name}{ext}" if si_idx == 1 else f"{si_base_path.name}_{si_idx}{ext}"
                        )
                        part = part_path_for(dest)
                        part.write_bytes(fobj.read())
                        if ext.lower() == ".pdf":
                            ok, _ = looks_like_valid_pdf_file(part, stage="si", main_pdf_path=main_pdf_path)
                            if not ok:
                                cleanup_part_file(part)
                                si_idx -= 1
                                continue
                        finalize_part_file(part, dest)
                        saved_si.append(dest)
    except Exception:
        pass
    finally:
        cleanup_part_file(tmp_arch)
    return saved_si


async def try_download_oa_ref(
    ref: dict[str, Any],
    dest_path: Path,
    *,
    cfg: Optional[Config] = None,
    si_base_path: Optional[Path] = None,
    download_si: bool = False,
) -> dict[str, Any]:
    """Attempt zero-browser OA download for a single reference with fallback across tiers."""
    eff_cfg = cfg or load_config()
    ua = user_agent_from(eff_cfg)
    candidates = _build_candidate_oa_urls(ref, eff_cfg)

    last_reason = "no_oa_url"
    for url, oa_src, oa_ver in candidates:
        ok, reason = await _download_to_part_and_verify(url, dest_path, ref, eff_cfg, ua)
        if ok:
            si_paths: list[Path] = []
            if download_si and si_base_path is not None and ref.get("pmcid"):
                si_paths = await _try_fetch_pmc_si_archive(
                    str(ref["pmcid"]),
                    si_base_path,
                    dest_path,
                    eff_cfg,
                    ua,
                )
            return {
                "ok": True,
                "path": dest_path,
                "si_paths": si_paths,
                "oa_source": oa_src,
                "oa_version": oa_ver,
                "url": url,
                "reason": "ok",
            }
        last_reason = reason

    return {
        "ok": False,
        "path": None,
        "si_paths": [],
        "oa_source": ref.get("oa_source") or "",
        "oa_version": ref.get("oa_version") or "",
        "url": "",
        "reason": last_reason,
    }


async def run_oa_fast_lane(
    refs: list[dict[str, Any]],
    project_dir: Path,
    *,
    cfg: Optional[Config] = None,
    layout: str = "split-si",
    download_si: bool = True,
    enrich: bool = True,
    event_bus: Any = None,
    store: Any = None,
    max_id: Optional[int] = None,
) -> dict[str, Any]:
    """Run parallel OA fast lane across *refs* before browser launch."""
    eff_cfg = cfg or load_config()
    if not eff_cfg.oa.enabled:
        return {"downloaded": [], "already_exists": [], "remaining": list(refs)}

    if enrich:
        await asyncio.to_thread(enrich_oa_metadata, refs, cfg=eff_cfg)

    eff_max_id = max_id if max_id is not None else max((int(r["id"]) for r in refs), default=99)
    sem = asyncio.Semaphore(max(1, eff_cfg.oa.max_concurrency))

    downloaded: list[dict[str, Any]] = []
    already_exists: list[dict[str, Any]] = []
    remaining: list[dict[str, Any]] = []

    def _rel_str(p: Path) -> str:
        try:
            return p.resolve().relative_to(project_dir.resolve()).as_posix()
        except Exception:
            return str(p)

    async def _process_one(ref: dict[str, Any]) -> tuple[str, dict[str, Any], Optional[dict[str, Any]]]:
        existing = find_existing_main_pdf(ref, project_dir, layout=layout, max_id=eff_max_id)
        if existing is not None:
            return "exists", ref, {"path": existing}

        main_dest, si_base = ref_output_paths(ref, project_dir, layout=layout, max_id=eff_max_id)
        async with sem:
            res = await try_download_oa_ref(
                ref,
                main_dest,
                cfg=eff_cfg,
                si_base_path=si_base,
                download_si=download_si,
            )
        return ("ok" if res["ok"] else "miss"), ref, res

    outcomes = await asyncio.gather(*(_process_one(r) for r in refs))
    for status_tag, ref, info in outcomes:
        if status_tag == "exists":
            already_exists.append(ref)
            if event_bus is not None:
                event_bus.emit("oa_fast_lane", "check_existing", STATUS_ALREADY_EXISTS, ref=ref)
        elif status_tag == "ok" and info is not None:
            downloaded.append(ref)
            ref["oa_source"] = info.get("oa_source") or ref.get("oa_source")
            ref["oa_version"] = info.get("oa_version") or ref.get("oa_version")
            size_kb = Path(info["path"]).stat().st_size // 1024
            if store is not None:
                store.upsert_ref_result(
                    {
                        "id": ref["id"],
                        "doi": ref.get("doi") or "",
                        "label": ref.get("label") or "",
                        "publisher": ref.get("publisher") or "",
                        "pdf_status": f"{STATUS_DOWNLOADED} ({size_kb} KB)",
                        "si_status": (
                            f"{STATUS_DOWNLOADED} ({len(info['si_paths'])} files)"
                            if info.get("si_paths")
                            else ""
                        ),
                        "main_path": _rel_str(Path(info["path"])),
                        "si_paths": [_rel_str(Path(p)) for p in info.get("si_paths") or []],
                        "oa_source": ref.get("oa_source") or "",
                        "backend_used": "oa_fast_lane",
                    }
                )
            if event_bus is not None:
                event_bus.emit(
                    "oa_fast_lane",
                    "download",
                    STATUS_DOWNLOADED,
                    url=str(info.get("url") or ""),
                    detail=str(info.get("oa_source") or ""),
                    ref=ref,
                )
        else:
            remaining.append(ref)
            if event_bus is not None:
                event_bus.emit(
                    "oa_fast_lane",
                    "fallback",
                    "browser_needed",
                    detail=str((info or {}).get("reason") or "no_oa"),
                    ref=ref,
                )

    return {
        "downloaded": downloaded,
        "already_exists": already_exists,
        "remaining": remaining,
    }


__all__ = [
    "deterministic_oa_urls",
    "enrich_oa_metadata",
    "looks_like_valid_pdf_file",
    "run_oa_fast_lane",
    "try_download_oa_ref",
    "verify_pdf_matches_ref",
]
