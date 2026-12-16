"""Browser session management, access barrier detection, and page-scoped capture."""

from ref_downloader.browser.barriers import (
    ManualInterventionRequired,
    detect_institutional_auth_redirect,
    detect_institutional_paywall,
    handle_access_barrier,
    inspect_access_barrier,
    page_marker_snapshot,
)
from ref_downloader.browser.capture import (
    looks_like_valid_pdf,
    save_from_cdp_pdf_capture,
    start_cdp_pdf_capture,
    stop_cdp_pdf_capture,
    try_direct_asset,
    try_direct_pdf,
)
from ref_downloader.browser.cloak import is_cloakbrowser_available
from ref_downloader.browser.session import BrowserSessionManager

__all__ = [
    "BrowserSessionManager",
    "ManualInterventionRequired",
    "detect_institutional_auth_redirect",
    "detect_institutional_paywall",
    "handle_access_barrier",
    "inspect_access_barrier",
    "is_cloakbrowser_available",
    "looks_like_valid_pdf",
    "page_marker_snapshot",
    "save_from_cdp_pdf_capture",
    "start_cdp_pdf_capture",
    "stop_cdp_pdf_capture",
    "try_direct_asset",
    "try_direct_pdf",
]
