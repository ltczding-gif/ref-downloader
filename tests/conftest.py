"""pytest configuration: put the skill's scripts dir on sys.path so tests can
import the top-level modules (`_config`, `extract_refs`, `validate_refs`,
`run_ref_downloader`) directly.

After the Level-2 restructure the skill lives at `skills/ref-downloader/`
and its Python sources live at `skills/ref-downloader/scripts/`. Tests stay
at the repo's `tests/` directory; this conftest just patches sys.path to
reach the scripts.

`download_refs.py` is intentionally NOT imported by the test suite — its
module-level `from playwright.async_api import ...` would force `playwright`
as a hard test dependency. Browser-driven behavior is covered by the manual
smoke recipe in `tests/README.md`.
"""

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
SKILL_SCRIPTS = REPO_ROOT / "skills" / "ref-downloader" / "scripts"
for _path in (SRC_DIR, SKILL_SCRIPTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


@pytest.fixture(autouse=True)
def _hermetic_zotero_prefs(monkeypatch):
    """Never read the developer's real Zotero profile prefs.js during tests."""
    try:
        from ref_downloader.zotero import dedup as _dedup
    except Exception:
        return
    monkeypatch.setattr(_dedup, "_zotero_profile_prefs_files", lambda: [])


def make_pdf_bytes(text: str = "Sample academic paper text", *, pages: int = 1) -> bytes:
    """Create minimal valid PDF bytes offline via PyMuPDF for acceptance tests."""
    import fitz

    doc = fitz.open()
    try:
        for idx in range(max(1, pages)):
            page = doc.new_page()
            page.insert_text((72, 72), f"{text}\nPage {idx + 1}")
        return doc.tobytes()
    finally:
        doc.close()
