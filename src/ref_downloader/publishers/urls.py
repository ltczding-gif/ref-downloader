"""URL builders, selectors, and classification predicates for academic publishers.

This module contains ZERO Playwright or browser imports so it can be imported cleanly
in lightweight CLI, validation, OA fast-lane, and unit-test contexts.
"""

from __future__ import annotations

import html as html_lib
import re
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, unquote, urljoin, urlparse

# Expanded APS journal slugs (including Research, Applied, Fluids, PRX Energy/Quantum)
APS_JOURNAL_SLUGS: dict[str, str] = {
    "PhysRevMaterials": "prmaterials",
    "PhysRevLett": "prl",
    "PhysRevA": "pra",
    "PhysRevB": "prb",
    "PhysRevC": "prc",
    "PhysRevD": "prd",
    "PhysRevE": "pre",
    "PhysRevX": "prx",
    "RevModPhys": "rmp",
    "PhysRevResearch": "prresearch",
    "PhysRevApplied": "prapplied",
    "PhysRevFluids": "prfluids",
    "PRXEnergy": "prxenergy",
    "PRXQuantum": "prxquantum",
    "PRXLife": "prxlife",
    "PhysRevAccelBeams": "prab",
    "PhysRevSTAB": "prstab",
    "PhysRevPhysEducRes": "prper",
    "PhysRevSTPER": "prstper",
}

VIEWER_DOWNLOAD_SELECTORS: list[str] = [
    "#download",
    "#downloadButton",
    "button#download",
    "a#download",
    'button[aria-label*="download" i]',
    'a[aria-label*="download" i]',
    'button[title*="download" i]',
    'a[title*="download" i]',
    'button[data-l10n-id="download"]',
    'a[data-l10n-id="download"]',
    "cr-icon-button#download",
    'button:has-text("Download")',
    'a:has-text("Download")',
]

# Legitimate ad/tracker/social blocklist
VIEWER_SOURCE_BLOCKLIST: tuple[str, ...] = (
    "doubleclick.net",
    "googlesyndication.com",
    "googletagmanager.com",
    "google.com/recaptcha",
    "gstatic.com/recaptcha",
    "hcaptcha.com",
    "sharethis.com",
    "addthis.com",
    "facebook.com",
    "twitter.com",
    "linkedin.com",
)

# Legitimate promotional/preview PDF blocklist
PDF_PREVIEW_BLOCKLIST: tuple[str, ...] = (
    "ppreviews-acs",
    "/preview.pdf",
    "pb-assets",
    "wileychem",
    "wechat",
)

MAIN_PDF_SI_URL_TOKENS: tuple[str, ...] = (
    "article-supplement",
    "downloadsupplement",
    "/doi/suppl/",
    "/suppl_file/",
    "/suppdata/",
    "type=supplementary",
    "suppmat",
    "moesm",
    "/esm/",
    "supporting_information",
    "supplementary",
)

# Token-boundary SI filename/path suffix check for main-PDF blocking (never blocks e.g. `-si-based-anodes.pdf`)
_MAIN_PDF_SI_TOKEN_RE = re.compile(
    r"(?:^|[/_\-])(?:e?si)(?:[_\-]\d+|\d+)?(?=\.[a-z0-9]{2,5}(?:$|[?#])|$|[/?#])",
    re.IGNORECASE,
)

SI_DIRECT_FILE_EXTENSIONS: set[str] = {
    ".pdf",
    ".zip",
    ".doc",
    ".docx",
    ".csv",
    ".xls",
    ".xlsx",
    ".cif",
    ".txt",
    ".jpg",
    ".jpeg",
    ".png",
    ".tif",
    ".tiff",
    ".mol",
    ".mol2",
    ".mat",
    ".m",
    ".avi",
    ".mp4",
    ".mov",
    ".mpg",
    ".rar",
    ".7z",
    ".tar",
    ".gz",
    ".xyz",
}

KNOWN_ASSET_EXTENSIONS: frozenset[str] = frozenset(
    SI_DIRECT_FILE_EXTENSIONS | {".ppt", ".pptx", ".ods", ".rtf", ".xml", ".json", ".pdb", ".h5"}
)

PDF_SELECTORS: dict[str, list[str]] = {
    "acs": [
        'a[href*="/article-pdf/"]',
        "a.article-pdfLink",
        "a.al-link.pdf",
        'a[data-article-url*="article-pdf"]',
        'a[href*="/doi/pdf/"]',
        'a[title*="PDF"]',
        'a:has-text("Download PDF")',
        'a[href*="epdf"]',
    ],
    "oup": [
        'a.al-link.pdf',
        'a[href*="/article-pdf/"]',
        'a.article-pdfLink',
        'a:has-text("PDF")',
    ],
    "nature": [
        "a.c-pdf-download__link",
        'a[data-track-action="download pdf"]',
        'a[href*=".pdf"]:not([href*="MOESM"]):not([href*="/esm/"])',
        "div.c-pdf-download a",
        'a:has-text("Download PDF")',
        'a:has-text("PDF")',
    ],
    "science": [
        'a[href*="/doi/pdf/"]',
        'a[href*="epdf"]',
        'a:has-text("PDF")',
    ],
    "elsevier": [
        'a.link-button.accessbar-utility-link[target="_blank"][href*="pdfft"]',
        'a[aria-label*="View PDF. Opens in a new window."]',
        "a.pdf-download-btn-link",
        'a[href*="pdfft"]',
        'a[href*="/action/showPdf"]',
        'a[href*="/pdf"]',
        'a:has-text("Download PDF")',
        'a:has-text("View PDF")',
        'a:has-text("PDF")',
    ],
    "cell": [
        'a[href*="/action/showPdf"]',
        'a[href*="pdfft"]',
        'a.pdf-download-btn-link',
        'a:has-text("Download PDF")',
        'a:has-text("PDF")',
    ],
    "wiley": [
        'a[href*="pdfdirect"]',
        'a[href*="/doi/pdf/"]',
        'a[href*="/doi/epdf/"]',
        "a.pdf-download",
        'a:has-text("Download PDF")',
        'a:has-text("PDF")',
    ],
    "rsc": [
        'a[href*="/article-pdf/"]',
        'a[href*="articlepdf"]',
        "a.article-pdfLink",
        "a.al-link.pdf",
        "a.btn--pdf",
        'a:has-text("Article PDF")',
        'a:has-text("Download PDF")',
        'a:has-text("PDF")',
    ],
    "springer": [
        'a[data-track-action*="pdf"]',
        'a[href*="content/pdf"]',
        'a:has-text("Download PDF")',
    ],
    "bmc": [
        'a[data-track-action*="pdf"]',
        'a[href*="track/pdf"]',
        'a[href*="content/pdf"]',
        'a:has-text("Download PDF")',
    ],
    "palgrave": [
        'a[data-track-action*="pdf"]',
        'a[href*="content/pdf"]',
        'a:has-text("Download PDF")',
    ],
    "pnas": [
        'a[href*="/doi/pdf/"]',
        'a:has-text("PDF")',
    ],
    "ecs": [
        'a[href$="/pdf"]',
        'a[href*="/article/"][href*="/pdf"]',
        'a:has-text("Full Text PDF")',
        'a:has-text("Download article PDF")',
        'a:has-text("PDF")',
    ],
    "iop": [
        'a[href$="/pdf"]',
        'a[href*="/article/"][href*="/pdf"]',
        'a:has-text("Full Text PDF")',
        'a:has-text("Download article PDF")',
        'a:has-text("PDF")',
    ],
    "aas": [
        'a[href$="/pdf"]',
        'a[href*="/article/"][href*="/pdf"]',
        'a:has-text("PDF")',
    ],
    "aip": [
        'a[href*="/article-pdf/"]',
        'a[href*="/pdf/"]',
        'a[data-article-url*="pdf"]',
        'a:has-text("PDF")',
        'a:has-text("Download PDF")',
        'button:has-text("PDF")',
        'a[href*=".pdf"]',
    ],
    "avs": [
        'a[href*="/article-pdf/"]',
        'a[href*="/pdf/"]',
        'a:has-text("PDF")',
        'a:has-text("Download PDF")',
        'button:has-text("PDF")',
    ],
    "spie": [
        'a[href*="/article-pdf/"]',
        'a[href*="/pdf"]',
        'a:has-text("PDF")',
    ],
    "asme": [
        'a[href*="/article-pdf/"]',
        'a[href*="/pdf"]',
        'a:has-text("PDF")',
    ],
    "ieee": [
        'a[href*="/stamp/"]',
        'a[href*="getPDF.jsp"]',
        "a.stats-document-lh-action-downloads-PDF",
        'a:has-text("PDF")',
        'button:has-text("PDF")',
    ],
    "aps": [
        'a[href*="/pdf/"]',
        'a:has-text("PDF")',
        'a:has-text("Download PDF")',
    ],
    "annualreviews": [
        'a[href*="/doi/pdf/"]',
        'a[href*="/docserver/"]',
        'a:has-text("PDF")',
        'a:has-text("Download PDF")',
    ],
    "tandfonline": [
        'a[href*="/doi/pdf/"]',
        'a[href*="/doi/epdf/"]',
        'a[href*="download?"]',
        'a:has-text("PDF")',
        'a:has-text("Download PDF")',
    ],
    "sage": [
        'a[href*="/doi/pdf/"]',
        'a[href*="/doi/epdf/"]',
        'a:has-text("PDF")',
    ],
    "acm": [
        'a[href*="/doi/pdf/"]',
        'a[href*="/doi/epdf/"]',
        'a:has-text("PDF")',
    ],
    "asce": [
        'a[href*="/doi/pdf/"]',
        'a[href*="/doi/epdf/"]',
        'a:has-text("PDF")',
    ],
    "osa": [
        'a[href*="viewmedia"]',
        'a[href*="/pdf"]',
        'a:has-text("PDF")',
        'a:has-text("Download PDF")',
    ],
    "optica": [
        'a[href*="viewmedia"]',
        'a[href*="/pdf"]',
        'a:has-text("PDF")',
        'a:has-text("Download PDF")',
    ],
    "kps": [
        'a[href*=".pdf"]',
        'a:has-text("PDF")',
    ],
    "beilstein": [
        'a[href*="/downloads/pdf/"]',
        'a[href*="/content/pdf/"]',
        'a[href*=".pdf"]',
        'a:has-text("PDF")',
        'a:has-text("Download PDF")',
    ],
    "ccs": [
        "a.navbar-download",
        'a[href*="/doi/pdf/"]',
        'a[href*="/doi/epdf/"]',
        'a:has-text("PDF")',
    ],
    "cup": [
        'a[href*="/core/services/aop-cambridge-core/content/view/"]',
        'a[href$=".pdf"]',
        'a:has-text("Download PDF")',
        'a:has-text("PDF")',
    ],
    "degruyter": [
        'a[href*="/pdf"]',
        'a[href*=".pdf"]',
        'a:has-text("Download PDF")',
    ],
    "worldscientific": [
        'a[href*="/doi/pdf/"]',
        'a[href*="/doi/epdf/"]',
        'a:has-text("PDF")',
    ],
    "royalsociety": [
        'a[href*="/doi/pdf/"]',
        'a[href*="/doi/epdf/"]',
        'a:has-text("PDF")',
    ],
    "mdpi": [
        'a[href$="/pdf"]',
        'a.UD_ArticlePDF',
        'a:has-text("Download PDF")',
    ],
    "frontiers": [
        'a[href*="/pdf"]',
        'a.download-files-pdf',
        'a:has-text("Download PDF")',
    ],
    "plos": [
        'a#downloadPdf',
        'a[href*="file?id="][href*="type=printable"]',
        'a:has-text("Download PDF")',
    ],
    "elife": [
        'a[href$=".pdf"]',
        'a[data-download-type="article-pdf"]',
        'a:has-text("Download PDF")',
    ],
    "arxiv": [
        'a.download-pdf',
        'a[href*="/pdf/"]',
    ],
    "biorxiv": [
        'a.article-dl-pdf-link',
        'a[href$=".full.pdf"]',
    ],
    "medrxiv": [
        'a.article-dl-pdf-link',
        'a[href$=".full.pdf"]',
    ],
    "chemrxiv": [
        'a[href*=".pdf"]',
        'a:has-text("Download PDF")',
    ],
    "sciengine": [
        'a[href*="/doi/pdf"]',
        'a[href*=".pdf"]',
        'a:has-text("PDF")',
    ],
    "magtech": [
        'a[href*="attach_file"]',
        'a[href*="article/download"]',
        'a[href*=".pdf"]',
        'a:has-text("PDF")',
    ],
    "ojs": [
        'a.obj_galley_link.pdf',
        'a[href*="/article/download/"]',
        'a[href*="/article/view/"]',
        'a:has-text("PDF")',
    ],
}

SI_REGEX_PATTERNS: dict[str, list[str]] = {
    "generic": [
        r'(https://static-content\.springer\.com/esm/[^"\'>\s]+)',
        r'href=[\"\'](/doi/suppl/[^\"\']+)[\"\']',
        r'(https://(?:www\.)?rsc\.org/suppdata/[^"\'>\s]+)',
        r'((?:https://[^"\'>\s]+|/[^"\'>\s]+)mmc\d+\.[^"\'>\s]+)',
        r'(https://ars\.els-cdn\.com/content/image/[^"\'>\s]*-mmc\d+\.[^"\'>\s]+)',
        r'((?:https://[^"\'>\s]+|/[^"\'>\s]+)[_\-]si(?:[_\-]\d+|\d+)?\.(?:pdf|zip|docx?|csv|xlsx?|cif|mp4|mov))',
        r'((?:https://[^"\'>\s]+|/[^"\'>\s]+)supporting[^"\'>\s]+\.(?:pdf|zip|docx?|csv|xlsx?|cif))',
        r'href=[\"\']([^\"\']*type=supplementary[^\"\']+)[\"\']',
    ],
    "plos": [
        r'href=[\"\']([^\"\']*article/file\?[^\"\']*type=supplementary[^\"\']+)[\"\']',
        r'href=[\"\']([^\"\']*journal\.(?:pone|ppat|pgen|pbio|pcbi|pntd|pmed)\.\d+\.s\d{3}[^\"\']*)[\"\']',
    ],
    "wiley": [
        r'href=[\"\']([^\"\']*/action/downloadSupplement\?[^\"\']+)[\"\']',
    ],
    "acs": [
        r'href=[\"\']([^\"\']*/article-supplement/[^\"\']+)[\"\']',
        r'href=[\"\'](/doi/suppl/[^\"\']+/suppl_file/[^\"\']+)[\"\']',
        r'href=[\"\'](/doi/suppl/[^\"\']+\.pdf)[\"\']',
    ],
    "rsc": [
        r'(https://(?:www\.)?rsc\.org/suppdata/[^"\'>\s]+)',
    ],
    "nature": [
        r'(https://static-content\.springer\.com/esm/[^"\'>\s]+)',
    ],
    "springer": [
        r'(https://static-content\.springer\.com/esm/[^"\'>\s]+)',
    ],
    "bmc": [
        r'(https://static-content\.springer\.com/esm/[^"\'>\s]+)',
    ],
    "elsevier": [
        r'(https://ars\.els-cdn\.com/content/image/[^"\'>\s]*-mmc\d+\.[^"\'>\s]+)',
        r'((?:https://[^"\'>\s]+|/[^"\'>\s]+)mmc\d+\.[^"\'>\s]+)',
    ],
    "cell": [
        r'(https://ars\.els-cdn\.com/content/image/[^"\'>\s]*-mmc\d+\.[^"\'>\s]+)',
        r'((?:https://[^"\'>\s]+|/[^"\'>\s]+)mmc\d+\.[^"\'>\s]+)',
    ],
    "tandfonline": [
        r'href=[\"\'](/doi/suppl/[^\"\']+)[\"\']',
        r'href=[\"\']([^\"\']*/doi/suppl/[^\"\']+)[\"\']',
    ],
    "aps": [
        r'href=[\"\']([^\"\']*/supplemental/[^\"\']+)[\"\']',
    ],
    "ccs": [
        r'href=[\"\']([^\"\']*/action/downloadSupplement\?[^\"\']+)[\"\']',
        r'href=[\"\'](/doi/suppl/[^\"\']+)[\"\']',
    ],
    "science": [
        r'href=[\"\']([^\"\']*/doi/suppl/[^\"\']+)[\"\']',
    ],
    "pnas": [
        r'href=[\"\']([^\"\']*/doi/suppl/[^\"\']+)[\"\']',
    ],
    "beilstein": [
        r'href=[\"\']([^\"\']*suppl[^\"\']*\.(?:pdf|zip|docx?|xlsx?|cif))[\"\']',
    ],
    "mdpi": [
        r'href=[\"\']([^\"\']*/article/10\.3390/[^\"\']+/s\d{1,3}(?:\?[^\"\']*)?)[\"\']',
        r'href=[\"\'](https?://(?:www\.)?mdpi\.com/[^\"\']+/s\d{1,3}(?:\?[^\"\']*)?)[\"\']',
        r'href=[\"\'](https?://[^\"\']*mdpi-res\.com/[^\"\']*(?:suppl|[_\-]s\d{2,4})[^\"\']*)[\"\']',
    ],
}

SI_WAIT_BUDGET_MS: dict[str, int] = {
    "elsevier": 5500,
    "cell": 5500,
    "wiley": 1800,
    "acs": 1200,
    "rsc": 1500,
    "nature": 1500,
    "springer": 1500,
    "annualreviews": 1800,
    "tandfonline": 1500,
    "aip": 2000,
    "avs": 2000,
    "ecs": 1200,
    "iop": 1200,
    "aps": 1500,
}


def unique_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def normalize_href(base_url: str, href: Optional[str]) -> Optional[str]:
    if not href:
        return None
    return urljoin(base_url, href)


def lower_unquoted(text: str) -> str:
    return unquote(text or "").lower()


def is_http_url(url: str) -> bool:
    return urlparse(url or "").scheme.lower() in ("http", "https")


def host_matches_suffix(host: str, suffixes: tuple[str, ...]) -> bool:
    h = (host or "").lower()
    return any(h == suffix.lstrip(".") or h.endswith(suffix) for suffix in suffixes)


def url_asset_extension(url: str) -> str:
    parsed = urlparse(url or "")
    ext = Path(unquote(parsed.path)).suffix.lower()
    if ext in KNOWN_ASSET_EXTENSIONS:
        return ext

    query = parse_qs(parsed.query)
    for key in ("file", "filename", "name", "download", "attachment"):
        for value in query.get(key) or []:
            q_ext = Path(unquote(value)).suffix.lower()
            if q_ext in KNOWN_ASSET_EXTENSIONS:
                return q_ext

    match = re.search(
        r"/article-supplement/\d+/(pdf|docx|doc|xlsx|xls|zip|csv|mp4|mov|cif|txt|pptx|ppt)(?:/|$)",
        parsed.path or "",
        re.IGNORECASE,
    )
    if match:
        cand = f".{match.group(1).lower()}"
        if cand in KNOWN_ASSET_EXTENSIONS:
            return cand
    return ""


def is_non_pdf_asset_url(url: str) -> bool:
    ext = url_asset_extension(url)
    return bool(ext) and ext != ".pdf"


def content_type_to_asset_ext(content_type: str) -> str:
    ct = (content_type or "").lower()
    if "application/pdf" in ct:
        return ".pdf"
    if "wordprocessingml.document" in ct:
        return ".docx"
    if "application/msword" in ct:
        return ".doc"
    if "spreadsheetml.sheet" in ct:
        return ".xlsx"
    if "application/vnd.ms-excel" in ct:
        return ".xls"
    if "presentationml.presentation" in ct:
        return ".pptx"
    if "application/vnd.ms-powerpoint" in ct:
        return ".ppt"
    if "application/zip" in ct or "application/x-zip" in ct:
        return ".zip"
    if "text/csv" in ct:
        return ".csv"
    if "text/plain" in ct:
        return ".txt"
    if "chemical/x-cif" in ct:
        return ".cif"
    if "video/mp4" in ct:
        return ".mp4"
    if "video/quicktime" in ct:
        return ".mov"
    if "video/x-msvideo" in ct:
        return ".avi"
    if "image/png" in ct:
        return ".png"
    if "image/jpeg" in ct:
        return ".jpg"
    if "image/tiff" in ct:
        return ".tif"
    return ""


def content_disposition_asset_ext(content_disposition: str) -> str:
    """Extract a whitelisted asset extension from an HTTP Content-Disposition header."""
    cd = (content_disposition or "").strip()
    if not cd:
        return ""
    candidates: list[str] = []
    # Prefer RFC 5987 filename*=UTF-8''... over plain filename=...
    m_star = re.search(r"filename\*\s*=\s*(?:[^']*''|\"?)([^\";]+)", cd, re.IGNORECASE)
    if m_star:
        candidates.append(unquote(m_star.group(1).strip().strip('"')))
    m_plain = re.search(r'filename\s*=\s*(?:"([^"]+)"|([^\s;]+))', cd, re.IGNORECASE)
    if m_plain:
        raw_fn = (m_plain.group(1) or m_plain.group(2) or "").strip()
        candidates.append(unquote(raw_fn))
    for fname in candidates:
        ext = Path(fname).suffix.lower()
        if ext in KNOWN_ASSET_EXTENSIONS:
            return ext
    return ""


def rsc_article_parts_from_doi(doi: str) -> Optional[tuple[int, str, str]]:
    """Return ``(year, journal_code, article_code)`` for RSC DOI codes.

    P0 FIX: RSC DOI leading letter encodes decade:
      a -> 1990s, b -> 2000s, c -> 2010s, d -> 2020s, e -> 2030s, f -> 2040s.
    Supports both modern (e.g. ``c3ee41234a``, ``d4ta00001a``) and legacy
    (e.g. ``b912345a``) RSC article codes.
    """
    if not (doi or "").lower().startswith("10.1039/"):
        return None
    code = doi.split("/", 1)[1].strip().lower()
    modern = re.match(r"^([a-f])(\d)([a-z]{2})\d+[a-z]?$", code)
    if modern:
        letter = modern.group(1)
        year_digit = int(modern.group(2))
        decade = 1990 + (ord(letter) - ord("a")) * 10
        return decade + year_digit, modern.group(3), code

    legacy = re.match(r"^([a-f])(\d)\d+[a-z]?$", code)
    if legacy:
        letter = legacy.group(1)
        year_digit = int(legacy.group(2))
        decade = 1990 + (ord(letter) - ord("a")) * 10
        return decade + year_digit, "", code

    return None


def rsc_articlelanding_url_from_doi(doi: str) -> Optional[str]:
    parts = rsc_article_parts_from_doi(doi)
    if not parts or not parts[1]:
        return None
    year, journal_code, article_code = parts
    return f"https://pubs.rsc.org/en/content/articlelanding/{year}/{journal_code}/{article_code}"


def rsc_articlepdf_url_from_doi(doi: str) -> Optional[str]:
    parts = rsc_article_parts_from_doi(doi)
    if not parts or not parts[1]:
        return None
    year, journal_code, article_code = parts
    return f"https://pubs.rsc.org/en/content/articlepdf/{year}/{journal_code}/{article_code}"


def rsc_articlepdf_url_from_landing(url: str) -> Optional[str]:
    """RSC article pages expose a stable articlepdf URL after doi.org redirects."""
    parsed = urlparse(url or "")
    if "pubs.rsc.org" not in parsed.netloc.lower():
        return None
    path = parsed.path or ""
    if "/articlepdf/" in path:
        return url
    if "/articlelanding/" not in path:
        return None
    return parsed._replace(
        path=path.replace("/articlelanding/", "/articlepdf/", 1),
        query="",
        fragment="",
    ).geturl()


def aps_journal_slug_from_doi(doi: str) -> Optional[str]:
    if not (doi or "").lower().startswith("10.1103/"):
        return None
    suffix = doi.split("/", 1)[1]
    journal = suffix.split(".", 1)[0]
    slug = APS_JOURNAL_SLUGS.get(journal)
    if slug:
        return slug
    # Case-insensitive fallback match
    jl = journal.lower()
    for key, val in APS_JOURNAL_SLUGS.items():
        if key.lower() == jl:
            return val
    return None


def aps_pdf_url_from_doi(doi: str) -> Optional[str]:
    slug = aps_journal_slug_from_doi(doi)
    if not slug:
        return None
    return f"https://journals.aps.org/{slug}/pdf/{doi}"


def aps_si_urls_from_doi(doi: str) -> list[str]:
    slug = aps_journal_slug_from_doi(doi)
    if not slug:
        return []
    return [f"https://journals.aps.org/{slug}/supplemental/{doi}"]


def ieee_arnumber_from_url(url: str) -> Optional[str]:
    parsed = urlparse(url or "")
    if "ieeexplore.ieee.org" not in parsed.netloc.lower():
        return None
    query = parse_qs(parsed.query or "")
    for key in ("arnumber", "tp"):
        for value in query.get(key) or []:
            if re.fullmatch(r"\d+", value or ""):
                return value
    match = re.search(r"/document/(\d+)", parsed.path or "")
    if match:
        return match.group(1)
    return None


def ieee_stamp_url_from_page_url(url: str) -> Optional[str]:
    arnumber = ieee_arnumber_from_url(url)
    if not arnumber:
        return None
    return f"https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber={arnumber}"


def ieee_getpdf_url_from_arnumber(arnumber: str) -> Optional[str]:
    cleaned = re.sub(r"\D", "", arnumber or "")
    if not cleaned:
        return None
    return f"https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber={cleaned}&ref="


def cell_showpdf_url_from_pii(pii: str) -> Optional[str]:
    clean_pii = re.sub(r"[^A-Za-z0-9\-().]", "", pii or "").strip()
    if not clean_pii:
        return None
    return f"https://www.cell.com/action/showPdf?pii={clean_pii}"


def beilstein_urls_from_doi(doi: str) -> list[str]:
    if not (doi or "").lower().startswith("10.3762/"):
        return []
    suffix = doi.split("/", 1)[1].strip()
    parts = suffix.split(".")
    if len(parts) >= 3 and parts[0].lower() in ("bjnano", "bjoc"):
        journal = parts[0].lower()
        issn = "1860-5397" if journal == "bjoc" else "2190-4286"
        urls_out: list[str] = []
        if parts[-2].isdigit() and parts[-1].isdigit():
            urls_out.append(f"https://www.beilstein-journals.org/{journal}/content/pdf/{issn}-{parts[-2]}-{parts[-1]}.pdf")
        urls_out.append(f"https://www.beilstein-journals.org/{journal}/content/pdf/{suffix}.pdf")
        return urls_out
    return []


def tandfonline_pdf_url_from_doi(doi: str) -> str:
    return f"https://www.tandfonline.com/doi/pdf/{doi}?needAccess=true"


def tandfonline_si_url_from_doi(doi: str) -> str:
    return f"https://www.tandfonline.com/doi/suppl/{doi}"


def annualreviews_pdf_url_from_doi(doi: str) -> str:
    return f"https://www.annualreviews.org/doi/pdf/{doi}"


def direct_pdf_url(doi: str, publisher: str) -> Optional[str]:
    """Construct direct PDF download URL. Returns None when landing/click flow is required."""
    pub = (publisher or "").lower()
    doi_l = (doi or "").strip().lower()
    if pub == "rsc":
        return rsc_articlepdf_url_from_doi(doi)
    if pub == "aps":
        return aps_pdf_url_from_doi(doi)
    if pub == "nature":
        if doi_l.startswith("10.1038/"):
            nature_slug = doi.split("/")[-1].replace(".", "")
            return f"https://www.nature.com/articles/{nature_slug}.pdf"
        if doi_l.startswith("10.1007/"):
            return f"https://link.springer.com/content/pdf/{doi}.pdf"
        return None
    if pub == "arxiv":
        parts = re.split(r"arxiv\.", doi, maxsplit=1, flags=re.IGNORECASE)
        if len(parts) == 2 and parts[1]:
            return f"https://arxiv.org/pdf/{parts[1]}"
        return f"https://doi.org/{doi}"
    if pub == "elife":
        m_elife = re.search(r"elife\.(\d+)", doi, re.IGNORECASE)
        if m_elife:
            return f"https://elifesciences.org/articles/{m_elife.group(1)}.pdf"
        return f"https://doi.org/{doi}"

    urls: dict[str, str] = {
        "acs": f"https://pubs.acs.org/doi/pdf/{doi}",
        "science": f"https://www.science.org/doi/pdf/{doi}",
        "wiley": f"https://onlinelibrary.wiley.com/doi/pdfdirect/{doi}",
        "pnas": f"https://www.pnas.org/doi/pdf/{doi}",
        "springer": f"https://link.springer.com/content/pdf/{doi}.pdf",
        "bmc": f"https://link.springer.com/content/pdf/{doi}.pdf",
        "palgrave": f"https://link.springer.com/content/pdf/{doi}.pdf",
        "ecs": f"https://iopscience.iop.org/article/{doi}/pdf",
        "iop": f"https://iopscience.iop.org/article/{doi}/pdf",
        "aas": f"https://iopscience.iop.org/article/{doi}/pdf",
        "ccs": f"https://www.chinesechemsoc.org/doi/pdf/{doi}?download=true",
        "tandfonline": tandfonline_pdf_url_from_doi(doi),
        "sage": f"https://journals.sagepub.com/doi/pdf/{doi}",
        "acm": f"https://dl.acm.org/doi/pdf/{doi}",
        "asce": f"https://ascelibrary.org/doi/pdf/{doi}",
        "annualreviews": annualreviews_pdf_url_from_doi(doi),
        "worldscientific": f"https://www.worldscientific.com/doi/pdf/{doi}",
        "royalsociety": f"https://royalsocietypublishing.org/doi/pdf/{doi}",
        "biorxiv": f"https://www.biorxiv.org/content/{doi}.full.pdf",
        "medrxiv": f"https://www.medrxiv.org/content/{doi}.full.pdf",
    }
    return urls.get(pub)


def article_url(doi: str, publisher: str) -> str:
    """Article landing page URL (fallback)."""
    pub = (publisher or "").lower()
    doi_l = (doi or "").strip().lower()
    if pub == "rsc":
        return rsc_articlelanding_url_from_doi(doi) or f"https://doi.org/{doi}"
    if pub == "aps":
        slug = aps_journal_slug_from_doi(doi)
        if slug:
            return f"https://journals.aps.org/{slug}/abstract/{doi}"
    if pub == "nature":
        if doi_l.startswith("10.1038/"):
            nature_slug = doi.split("/")[-1].replace(".", "")
            return f"https://www.nature.com/articles/{nature_slug}"
        if doi_l.startswith("10.1007/"):
            return f"https://link.springer.com/article/{doi}"
        return f"https://doi.org/{doi}"
    urls: dict[str, str] = {
        "acs": f"https://pubs.acs.org/doi/{doi}",
        "science": f"https://www.science.org/doi/{doi}",
        "elsevier": f"https://doi.org/{doi}",
        "cell": f"https://doi.org/{doi}",
        "lancet": f"https://doi.org/{doi}",
        "keai": f"https://doi.org/{doi}",
        "wiley": f"https://onlinelibrary.wiley.com/doi/{doi}",
        "springer": f"https://link.springer.com/article/{doi}",
        "bmc": f"https://link.springer.com/article/{doi}",
        "palgrave": f"https://link.springer.com/article/{doi}",
        "pnas": f"https://www.pnas.org/doi/{doi}",
        "ecs": f"https://iopscience.iop.org/article/{doi}",
        "iop": f"https://iopscience.iop.org/article/{doi}",
        "aas": f"https://iopscience.iop.org/article/{doi}",
        "aip": f"https://doi.org/{doi}",
        "ieee": f"https://doi.org/{doi}",
        "annualreviews": f"https://www.annualreviews.org/content/journals/{doi}",
        "tandfonline": f"https://www.tandfonline.com/doi/full/{doi}",
        "sage": f"https://journals.sagepub.com/doi/{doi}",
        "acm": f"https://dl.acm.org/doi/{doi}",
        "asce": f"https://ascelibrary.org/doi/{doi}",
        "osa": f"https://doi.org/{doi}",
        "optica": f"https://doi.org/{doi}",
        "kps": f"https://doi.org/{doi}",
        "avs": f"https://doi.org/{doi}",
        "beilstein": f"https://doi.org/{doi}",
        "chemrxiv": f"https://doi.org/{doi}",
        "ccs": f"https://www.chinesechemsoc.org/doi/{doi}",
        "oup": f"https://doi.org/{doi}",
        "cup": f"https://doi.org/{doi}",
        "degruyter": f"https://doi.org/{doi}",
        "worldscientific": f"https://www.worldscientific.com/doi/{doi}",
        "royalsociety": f"https://royalsocietypublishing.org/doi/{doi}",
        "sciengine": f"https://doi.org/{doi}",
        "magtech": f"https://doi.org/{doi}",
    }
    return urls.get(pub, f"https://doi.org/{doi}")


def is_probable_pdf_source_url(url: str) -> bool:
    raw = (url or "").strip()
    if not raw:
        return False
    no_frag = raw.split("#", 1)[0]
    lowered = lower_unquoted(no_frag)
    if not lowered or lowered.startswith("javascript:"):
        return False
    if any(token in lowered for token in VIEWER_SOURCE_BLOCKLIST):
        return False
    if any(token in lowered for token in PDF_PREVIEW_BLOCKLIST):
        return False
    if url_asset_extension(no_frag) == ".pdf":
        return True
    parsed = urlparse(lowered)
    path_l = parsed.path or ""
    if "downloadsupplement" in path_l and ".pdf" in parsed.query:
        return True
    if re.search(
        r"(?:^|[&;])(?:file|filename|download|name|attachment)=[^&;#]+\.pdf(?:$|[&;#])",
        parsed.query,
    ):
        return True
    if "mimetype=application/pdf" in lowered:
        return True
    return any(
        token in path_l
        for token in (
            "/pdf/",
            "/article-pdf/",
            "pdfdirect",
            "pdfft",
            "/action/showpdf",
            "main.pdf",
            "/content/pdf/",
            "/docserver/fulltext/",
            "/stamp/stamp.jsp",
            "/stamppdf/getpdf.jsp",
            "/article/download/",
            "/track/pdf/",
        )
    ) or "/pdf?" in lowered or path_l.endswith("/pdf")


def is_blocked_pdf_response_url(url: str, stage: str = "") -> bool:
    lowered = lower_unquoted(url or "")
    if not lowered:
        return False
    if any(token in lowered for token in VIEWER_SOURCE_BLOCKLIST):
        return True
    if any(token in lowered for token in PDF_PREVIEW_BLOCKLIST):
        return True
    if stage == "main_pdf":
        if any(token in lowered for token in MAIN_PDF_SI_URL_TOKENS):
            return True
        if _MAIN_PDF_SI_TOKEN_RE.search(urlparse(lowered).path or ""):
            return True
    return False


def normalize_si_link(base_url: str, href: str) -> Optional[str]:
    raw_href = (href or "").strip()
    if not raw_href or raw_href.startswith("#") or raw_href.lower().startswith("javascript:"):
        return None
    full = normalize_href(base_url, raw_href)
    if not full or full.startswith("javascript:") or full.endswith("#"):
        return None
    parsed = urlparse(full)
    if not parsed.scheme.startswith("http"):
        return None
    cleaned = html_lib.unescape(full.split("#", 1)[0])
    # Reject self-page `#fragment` links that collapse back onto base_url
    base_clean = (base_url or "").split("#", 1)[0]
    if "#" in raw_href and cleaned == base_clean:
        return None
    return cleaned


__all__ = [
    "APS_JOURNAL_SLUGS",
    "KNOWN_ASSET_EXTENSIONS",
    "MAIN_PDF_SI_URL_TOKENS",
    "PDF_PREVIEW_BLOCKLIST",
    "PDF_SELECTORS",
    "SI_DIRECT_FILE_EXTENSIONS",
    "SI_REGEX_PATTERNS",
    "SI_WAIT_BUDGET_MS",
    "VIEWER_DOWNLOAD_SELECTORS",
    "VIEWER_SOURCE_BLOCKLIST",
    "annualreviews_pdf_url_from_doi",
    "aps_journal_slug_from_doi",
    "aps_pdf_url_from_doi",
    "aps_si_urls_from_doi",
    "article_url",
    "beilstein_urls_from_doi",
    "cell_showpdf_url_from_pii",
    "content_disposition_asset_ext",
    "content_type_to_asset_ext",
    "direct_pdf_url",
    "host_matches_suffix",
    "ieee_arnumber_from_url",
    "ieee_getpdf_url_from_arnumber",
    "ieee_stamp_url_from_page_url",
    "is_blocked_pdf_response_url",
    "is_http_url",
    "is_non_pdf_asset_url",
    "is_probable_pdf_source_url",
    "lower_unquoted",
    "normalize_href",
    "normalize_si_link",
    "rsc_article_parts_from_doi",
    "rsc_articlelanding_url_from_doi",
    "rsc_articlepdf_url_from_doi",
    "rsc_articlepdf_url_from_landing",
    "tandfonline_pdf_url_from_doi",
    "tandfonline_si_url_from_doi",
    "unique_preserve_order",
    "url_asset_extension",
]
