"""Publisher registry, DOI prefix mapping, Crossref member mapping, and platform classification.

This module intentionally contains ZERO Playwright or browser imports so it can be
imported safely in lightweight CLI, validation, and testing contexts.
"""

from __future__ import annotations

import re
from typing import Optional
from urllib.parse import urlparse

# DOI prefix -> canonical publisher key
PUBLISHER_MAP: dict[str, str] = {
    "10.1038": "nature",
    "10.1021": "acs",
    "10.1126": "science",
    "10.1016": "elsevier",
    "10.1002": "wiley",
    "10.1111": "wiley",
    "10.1029": "wiley",
    "10.1039": "rsc",
    "10.1007": "springer",
    "10.1147": "springer",
    "10.1186": "bmc",
    "10.1057": "palgrave",
    "10.1073": "pnas",
    "10.1149": "ecs",
    "10.1088": "iop",
    "10.1143": "iop",
    "10.3847": "aas",
    "10.1103": "aps",
    "10.1146": "annualreviews",
    "10.1080": "tandfonline",
    "10.1093": "oup",
    "10.1017": "cup",
    "10.1177": "sage",
    "10.1145": "acm",
    "10.1061": "asce",
    "10.1063": "aip",
    "10.1116": "avs",
    "10.1117": "spie",
    "10.1115": "asme",
    "10.1109": "ieee",
    "10.1364": "osa",
    "10.3938": "kps",
    "10.3762": "beilstein",
    "10.31635": "ccs",
    "10.48550": "arxiv",
    "10.1101": "biorxiv",
    "10.26434": "chemrxiv",
    "10.3390": "mdpi",
    "10.3389": "frontiers",
    "10.1371": "plos",
    "10.7554": "elife",
    "10.1360": "sciengine",
    "10.6023": "magtech",
    "10.3866": "magtech",
    "10.1515": "degruyter",
    "10.1142": "worldscientific",
    "10.1098": "royalsociety",
    "10.5796": "ecsj",
    "10.5281": "zenodo",
    "10.1246": "csj",
}

# Crossref member ID -> canonical publisher key
CROSSREF_MEMBER_MAP: dict[str, str] = {
    "311": "wiley",
    "297": "springer",
    "316": "acs",
    "78": "elsevier",
    "292": "rsc",
    "286": "oup",
    "317": "aip",
    "266": "iop",
    "263": "ieee",
    "193": "aps",
    "301": "tandfonline",
    "179": "sage",
    "320": "acm",
    "221": "science",
    "340": "plos",
    "98": "mdpi",
    "1965": "frontiers",
    "4374": "elife",
    "56": "cup",
}


def normalize_journal_name(journal: str) -> str:
    """Normalize a journal title for exact/safe-prefix publisher and short-label matching."""
    cleaned = re.sub(r"[^\w\s]", " ", (journal or "").lower())
    return re.sub(r"\s+", " ", cleaned).strip()


# Exact normalized canonical journal names -> publisher key.
# NOTE: Bare "science", "matter", and "electrochem" are NEVER matched via substring
# so journals like "National Science Review", "Science China", "Condensed Matter",
# and "Electrochemistry" are never misclassified.
JOURNAL_PUBLISHER_MAP: dict[str, str] = {
    "nature": "nature",
    "nature energy": "nature",
    "nature catalysis": "nature",
    "nature communications": "nature",
    "nature materials": "nature",
    "nature chemistry": "nature",
    "nature biotechnology": "nature",
    "nature nanotechnology": "nature",
    "nature physics": "nature",
    "nature photonics": "nature",
    "nature sustainability": "nature",
    "nature reviews chemistry": "nature",
    "nature reviews materials": "nature",
    "science": "science",
    "science advances": "science",
    "sci adv": "science",
    "journal of the american chemical society": "acs",
    "j am chem soc": "acs",
    "acs catalysis": "acs",
    "acs nano": "acs",
    "acs energy letters": "acs",
    "acs applied materials interfaces": "acs",
    "acs applied energy materials": "acs",
    "nano letters": "acs",
    "nano lett": "acs",
    "angewandte chemie": "wiley",
    "angewandte chemie international edition": "wiley",
    "advanced materials": "wiley",
    "advanced energy materials": "wiley",
    "advanced functional materials": "wiley",
    "chemsuschem": "wiley",
    "proceedings of the national academy of sciences": "pnas",
    "proceedings of the national academy of sciences of the united states of america": "pnas",
    "proc natl acad sci": "pnas",
    "proc natl acad sci u s a": "pnas",
    "pnas": "pnas",
    "ccs chemistry": "ccs",
    "journal of membrane science": "elsevier",
    "j membr sci": "elsevier",
    "journal of power sources": "elsevier",
    "j power sources": "elsevier",
    "matter": "elsevier",
    "joule": "elsevier",
    "chem": "elsevier",
    "cell": "cell",
    "journal of the electrochemical society": "ecs",
    "j electrochem soc": "ecs",
    "beilstein journal of nanotechnology": "beilstein",
    "beilstein journal of organic chemistry": "beilstein",
    "applied physics letters": "aip",
    "journal of applied physics": "aip",
    "journal of chemical physics": "aip",
    "physical review letters": "aps",
    "physical review b": "aps",
}

# Only unambiguous prefixes are checked when exact normalized match misses.
SAFE_JOURNAL_PREFIXES: tuple[tuple[str, str], ...] = (
    ("nature ", "nature"),
    ("nat ", "nature"),
    ("acs ", "acs"),
    ("j phys chem", "acs"),
    ("angew", "wiley"),
    ("beilstein ", "beilstein"),
)

# Short journal name mapping for human-readable labels
JOURNAL_SHORT: dict[str, str] = {
    "nature": "Nature",
    "nature energy": "NatEnergy",
    "nature catalysis": "NatCatal",
    "nature communications": "NatCommun",
    "nature materials": "NatMater",
    "nature biotechnology": "NatBiotechnol",
    "nature chemistry": "NatChem",
    "nature nanotechnology": "NatNano",
    "nature physics": "NatPhys",
    "nature photonics": "NatPhoton",
    "nature sustainability": "NatSustain",
    "science": "Science",
    "science advances": "SciAdv",
    "journal of the american chemical society": "JACS",
    "acs catalysis": "ACSCatal",
    "acs nano": "ACSNano",
    "acs energy letters": "ACSEnergyLett",
    "nano letters": "NanoLett",
    "the journal of physical chemistry b": "JPhysChemB",
    "the journal of physical chemistry c": "JPhysChemC",
    "the journal of physical chemistry letters": "JPhysChemLett",
    "journal of physical chemistry letters": "JPhysChemLett",
    "acs applied energy materials": "ACSApplEnergy",
    "acs applied materials & interfaces": "ACSApplMater",
    "acs applied materials interfaces": "ACSApplMater",
    "advanced materials": "AdvMater",
    "advanced energy materials": "AdvEnergyMater",
    "advanced functional materials": "AdvFunctMater",
    "angewandte chemie": "AngewChem",
    "angewandte chemie international edition": "AngewChem",
    "chemsuschem": "ChemSusChem",
    "journal of membrane science": "JMembrSci",
    "journal of power sources": "JPowerSources",
    "journal of the electrochemical society": "JElectrochemSoc",
    "proceedings of the national academy of sciences": "PNAS",
    "journal of materials chemistry a": "JMaterChemA",
    "journal of applied electrochemistry": "JApplElectrochem",
    "matter": "Matter",
    "joule": "Joule",
    "chem": "Chem",
    "ccs chemistry": "CCSchem",
    "beilstein journal of nanotechnology": "BJON",
    "national science review": "NatlSciRev",
    "physical review letters": "PhysRevLett",
    "applied physics letters": "ApplPhysLett",
}

# Mapping from publisher key -> 9 platform fingerprint adapter categories
PLATFORM_BY_PUBLISHER: dict[str, str] = {
    # 1. Silverchair
    "acs": "silverchair",
    "oup": "silverchair",
    "aip": "silverchair",
    "avs": "silverchair",
    "spie": "silverchair",
    "asme": "silverchair",
    "osa": "silverchair",
    "optica": "silverchair",
    # 2. Atypon / Literatum
    "wiley": "atypon",
    "sage": "atypon",
    "tandfonline": "atypon",
    "acm": "atypon",
    "asce": "atypon",
    "ccs": "atypon",
    "science": "atypon",
    "pnas": "atypon",
    # 3. ScienceDirect / Cell
    "elsevier": "elsevier",
    "cell": "elsevier",
    "lancet": "elsevier",
    "keai": "elsevier",
    # 4. SpringerNature
    "nature": "springer",
    "springer": "springer",
    "bmc": "springer",
    "palgrave": "springer",
    # 5. IOPscience
    "iop": "iop",
    "ecs": "iop",
    "aas": "iop",
    # 6. IEEE Xplore
    "ieee": "ieee",
    # 7. OA / Preprint Direct
    "arxiv": "oa_preprints",
    "biorxiv": "oa_preprints",
    "medrxiv": "oa_preprints",
    "chemrxiv": "oa_preprints",
    "mdpi": "oa_preprints",
    "frontiers": "oa_preprints",
    "plos": "oa_preprints",
    "elife": "oa_preprints",
    "beilstein": "oa_preprints",
    "pmc": "oa_preprints",
    "zenodo": "oa_preprints",
    # 8. OJS & Chinese Academic Platforms
    "ojs": "ojs_cn",
    "sciengine": "ojs_cn",
    "magtech": "ojs_cn",
    "ecsj": "ojs_cn",
    "csj": "ojs_cn",
    # 9. Generic Meta / Longtail
    "rsc": "longtail",
    "cup": "longtail",
    "degruyter": "longtail",
    "worldscientific": "longtail",
    "kps": "longtail",
    "annualreviews": "longtail",
    "aps": "longtail",
    "royalsociety": "longtail",
}

PUBLISHER_STRATEGIES: dict[str, dict[str, str]] = {
    "acs": {"family": "silverchair", "support": "stable", "min_test": "live_or_route_smoke"},
    "nature": {"family": "springer", "support": "stable", "min_test": "route_selector_smoke"},
    "science": {"family": "atypon", "support": "stable", "min_test": "viewer_regression_smoke"},
    "elsevier": {"family": "elsevier", "support": "specialized", "min_test": "live_pdfft_shell"},
    "wiley": {"family": "atypon", "support": "specialized", "min_test": "live_pdfdirect"},
    "rsc": {"family": "longtail", "support": "stable", "min_test": "route_selector_smoke"},
    "springer": {"family": "springer", "support": "stable", "min_test": "route_selector_smoke"},
    "pnas": {"family": "atypon", "support": "stable", "min_test": "route_selector_smoke"},
    "ecs": {"family": "iop", "support": "weak", "min_test": "live_barrier_or_viewer"},
    "iop": {"family": "iop", "support": "weak", "min_test": "live_barrier_or_viewer"},
    "aps": {"family": "longtail", "support": "weak", "min_test": "strategy_coverage_smoke"},
    "annualreviews": {"family": "longtail", "support": "weak", "min_test": "strategy_coverage_smoke"},
    "tandfonline": {"family": "atypon", "support": "weak", "min_test": "strategy_coverage_smoke"},
    "aip": {"family": "silverchair", "support": "specialized", "min_test": "loading_page_smoke"},
    "avs": {"family": "silverchair", "support": "specialized", "min_test": "loading_page_smoke"},
    "ieee": {"family": "ieee", "support": "stable", "min_test": "route_selector_smoke"},
    "osa": {"family": "silverchair", "support": "stable", "min_test": "route_selector_smoke"},
    "optica": {"family": "silverchair", "support": "stable", "min_test": "route_selector_smoke"},
    "kps": {"family": "longtail", "support": "stable", "min_test": "route_selector_smoke"},
    "beilstein": {"family": "oa_preprints", "support": "weak", "min_test": "strategy_coverage_smoke"},
    "ccs": {"family": "atypon", "support": "weak", "min_test": "cloudflare_blocked_official_route"},
}


def publisher_strategy(publisher: str) -> dict[str, str]:
    """Return strategy metadata dict for a canonical publisher key."""
    if publisher in PUBLISHER_STRATEGIES:
        return PUBLISHER_STRATEGIES[publisher]
    platform = PLATFORM_BY_PUBLISHER.get(publisher, "longtail")
    return {"family": platform, "support": "standard", "min_test": "strategy_coverage_smoke"}


# Explicit preprint/repository DOI prefixes that must never be overridden by
# a parent society/publisher Crossref member ID (e.g. ACS member 316 on ChemRxiv).
_PREPRINT_PREFIX_MAP: dict[str, str] = {
    "10.26434": "chemrxiv",
    "10.48550": "arxiv",
    "10.5281": "zenodo",
}

# bioRxiv / medRxiv numeric preprint suffix pattern under 10.1101 (distinct from CSHL journals like gad./gr./rna.)
_BIORXIV_PREPRINT_SUFFIX_RE = re.compile(r"^(?:\d{4}\.\d{2}\.\d{2}\.)?\d{5,8}(?:v\d+)?$", re.IGNORECASE)


def _classify_10_1101(suffix: str, journal_norm: str) -> Optional[str]:
    if "medrxiv" in journal_norm:
        return "medrxiv"
    if "biorxiv" in journal_norm:
        return "biorxiv"
    if _BIORXIV_PREPRINT_SUFFIX_RE.match((suffix or "").strip()):
        return "biorxiv"
    return None


def _member_publisher_override(member_str: str, prefix: str, journal_norm: str) -> Optional[str]:
    mapped = CROSSREF_MEMBER_MAP.get(member_str)
    if not mapped:
        return None
    if prefix in _PREPRINT_PREFIX_MAP:
        return _PREPRINT_PREFIX_MAP[prefix]
    if member_str == "297":
        if prefix == "10.1038":
            return "nature"
        if prefix == "10.1186":
            return "bmc"
        if prefix == "10.1057":
            return "palgrave"
        if prefix != "10.1007" and (
            journal_norm == "nature" or journal_norm.startswith("nature ") or journal_norm.startswith("nat ")
        ):
            return "nature"
        return "springer"
    if member_str == "78" and prefix in ("10.3866", "10.6023", "10.1360", "10.31635"):
        return PUBLISHER_MAP.get(prefix, mapped)
    if member_str == "316" and prefix == "10.26434":
        return "chemrxiv"
    if member_str == "317" and prefix == "10.1116":
        return "avs"
    if member_str == "266" and prefix == "10.1149":
        return "ecs"
    return mapped


def detect_publisher(
    doi: str,
    journal: str = "",
    member_id: Optional[str] = None,
) -> str:
    """Determine canonical publisher key.

    Priority order:
      0. Explicit preprint/repository DOI prefix (e.g. ChemRxiv 10.26434, arXiv 10.48550, numeric 10.1101 preprints)
      1. Crossref ``member_id`` (with sub-brand distinction such as Nature/BMC/AVS/ECS)
      2. DOI prefix ``PUBLISHER_MAP``
      3. Exact normalized ``JOURNAL_PUBLISHER_MAP`` or unambiguous ``SAFE_JOURNAL_PREFIXES``
    """
    doi_clean = (doi or "").strip().lower()
    prefix, suffix = doi_clean.split("/", 1) if "/" in doi_clean else ("", "")
    journal_norm = normalize_journal_name(journal)

    # 0. Explicit preprint/repository prefixes
    if prefix in _PREPRINT_PREFIX_MAP:
        return _PREPRINT_PREFIX_MAP[prefix]
    if prefix == "10.1101":
        rxiv = _classify_10_1101(suffix, journal_norm)
        if rxiv:
            return rxiv

    # 1. Crossref member_id
    if member_id is not None and str(member_id).strip():
        member_str = str(member_id).strip()
        by_member = _member_publisher_override(member_str, prefix, journal_norm)
        if by_member:
            return by_member

    # 2. DOI prefix (for 10.1101 non-preprint CSHL journals, do not force biorxiv)
    if prefix and prefix != "10.1101":
        by_prefix = PUBLISHER_MAP.get(prefix)
        if by_prefix:
            return by_prefix

    # 3. Exact normalized journal match + safe unambiguous prefixes
    if journal_norm:
        exact = JOURNAL_PUBLISHER_MAP.get(journal_norm)
        if exact:
            return exact
        for pfx, pub in SAFE_JOURNAL_PREFIXES:
            if journal_norm.startswith(pfx):
                if pub == "nature" and prefix == "10.1007":
                    return "springer"
                return pub

    return "unknown"


def _host_has_suffix(host: str, suffixes: tuple[str, ...]) -> bool:
    h = (host or "").lower().rstrip(".")
    return any(h == s or h.endswith(f".{s}") for s in suffixes)


def detect_platform(
    publisher: str = "",
    doi: str = "",
    url: str = "",
) -> str:
    """Resolve one of the 9 platform fingerprint adapter families."""
    pub = (publisher or "").strip().lower()
    if pub in PLATFORM_BY_PUBLISHER:
        return PLATFORM_BY_PUBLISHER[pub]

    if doi:
        inferred = detect_publisher(doi)
        if inferred in PLATFORM_BY_PUBLISHER:
            return PLATFORM_BY_PUBLISHER[inferred]

    host = (urlparse(url).hostname or "").lower() if url else ""
    if host:
        if _host_has_suffix(host, ("sciencedirect.com", "sciencedirectassets.com", "cell.com", "thelancet.com", "keaipublishing.com")):
            return "elsevier"
        if _host_has_suffix(host, ("pubs.acs.org", "acs.org", "academic.oup.com", "pubs.aip.org", "spiedigitallibrary.org", "asmedigitalcollection.asme.org", "opg.optica.org", "silverchair.com", "silverchair-cdn.com")):
            return "silverchair"
        if _host_has_suffix(host, ("onlinelibrary.wiley.com", "wiley.com", "sagepub.com", "tandfonline.com", "dl.acm.org", "ascelibrary.org", "chinesechemsoc.org", "science.org", "pnas.org", "literatumonline.com")):
            return "atypon"
        if _host_has_suffix(host, ("nature.com", "link.springer.com", "springer.com", "biomedcentral.com", "palgrave.com")):
            return "springer"
        if _host_has_suffix(host, ("iopscience.iop.org", "iopscience.org", "iop.org", "electrochem.org")):
            return "iop"
        if _host_has_suffix(host, ("ieeexplore.ieee.org", "ieee.org")):
            return "ieee"
        if _host_has_suffix(host, ("arxiv.org", "biorxiv.org", "medrxiv.org", "chemrxiv.org", "mdpi.com", "frontiersin.org", "plos.org", "elifesciences.org", "beilstein-journals.org", "europepmc.org")):
            return "oa_preprints"
        if _host_has_suffix(host, ("sciengine.com", "scichina.com", "magtech.com.cn")):
            return "ojs_cn"

    return "longtail"


def shorten_journal(journal: str) -> str:
    """Convert full journal name to short filename-friendly label token."""
    raw = (journal or "").strip()
    if not raw:
        return "Unknown"

    jl = raw.lower()
    if jl in JOURNAL_SHORT:
        return JOURNAL_SHORT[jl]

    norm = normalize_journal_name(raw)
    for full, short in JOURNAL_SHORT.items():
        if normalize_journal_name(full) == norm:
            return short

    words = [w for w in re.split(r"[\s/]+", raw) if w]
    if len(words) <= 2:
        cleaned = re.sub(r"[^A-Za-z0-9]", "", raw)[:15]
        return cleaned or "Unknown"
    initials = "".join(w[0].upper() for w in words if w and w[0].isalpha())[:10]
    return initials or "Unknown"


__all__ = [
    "CROSSREF_MEMBER_MAP",
    "JOURNAL_PUBLISHER_MAP",
    "JOURNAL_SHORT",
    "PLATFORM_BY_PUBLISHER",
    "PUBLISHER_MAP",
    "PUBLISHER_STRATEGIES",
    "SAFE_JOURNAL_PREFIXES",
    "detect_platform",
    "detect_publisher",
    "normalize_journal_name",
    "publisher_strategy",
    "shorten_journal",
]
