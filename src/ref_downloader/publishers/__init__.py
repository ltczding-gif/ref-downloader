"""Publisher metadata, classification, and platform adapters."""

from ref_downloader.publishers.registry import (
    CROSSREF_MEMBER_MAP,
    JOURNAL_PUBLISHER_MAP,
    JOURNAL_SHORT,
    PLATFORM_BY_PUBLISHER,
    PUBLISHER_MAP,
    PUBLISHER_STRATEGIES,
    SAFE_JOURNAL_PREFIXES,
    detect_platform,
    detect_publisher,
    normalize_journal_name,
    publisher_strategy,
    shorten_journal,
)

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
