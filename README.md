# ref-downloader

> **Stop losing an afternoon to chasing reference PDFs by hand.**  
> One DOI, PDF, `.bib`, `.ris`, or Zotero collection in — verified main PDFs, supplementary materials, and Zotero/Obsidian manifests out.

[![Version: 0.5.0](https://img.shields.io/badge/version-0.5.0-blue.svg)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

[中文完整文档 / Full Chinese version](README.zh.md)

> **Compliance note**: `ref-downloader` is **not** a paywall bypass tool. It relies strictly on public Open Access APIs, your legitimate institutional subscriptions/browser session, and interactive Human-in-the-Loop (HITL) verification.

## Highlights (v0.5.0)

- **Zero-browser OA fast lane**: Resolves and downloads Open Access papers in parallel before launching any browser (Tier 0 preprints/Gold OA → OpenAlex → Unpaywall → Europe PMC → Semantic Scholar → Crossref TDM) with PyMuPDF page-1/2 DOI/title verification.
- **Mode A & Native Mode B**: Mode A extracts all references of a paper (Crossref → OpenAlex → Semantic Scholar → OpenCitations → GROBID/PyMuPDF). Mode B natively accepts `.bib`, `.ris`, `.txt`/`.csv`, `arXiv:`, `PMID:`, `S2:`, `--zotero-collection`, `--pdf-dir`, `--single`, or topic queries.
- **9 Platform Fingerprint Adapters + Multi-SI Capture**: Universal `<meta name="citation_pdf_url">` / JSON-LD discovery plus specialized adapters for Silverchair, Atypon, Elsevier/Cell, SpringerNature, IOPscience, IEEE Xplore, OA/Preprints, OJS/Chinese platforms, and Longtail (multi-file SI with SHA256 deduplication against main PDFs).
- **Isolated Browser Profile & Cross-Platform Fallback**: Uses an isolated persistent profile by default (`%LOCALAPPDATA%\ref-downloader\edge-profile` on Windows, `~/.local/share/ref-downloader/edge-profile` on macOS/Linux) so your daily browser stays open. Uses Microsoft Edge when installed and gracefully falls back to Playwright Chromium, with optional lazy CloakBrowser routing on bot challenges.
- **Optional Local-Proxy / Campus-Network Bypass**: For users running a local proxy (e.g., Clash / Mihomo) on a campus network, academic publisher domains can bypass the proxy while metadata APIs follow `[network].api_proxy` (optional; see [docs/CLASH_BYPASS.md](docs/CLASH_BYPASS.md)).
- **Zotero Dedup, Layouts & Exports**: Optional read-only Zotero SQLite deduplication (`--zotero-dedup skip|si-only|link|copy`), `split-si` / `per-paper` / `flat` layouts, and `zotero_import.rdf`, `manifest.bib`, `manifest.ris`, `manifest.json`, and `report.md` exports.
- **Optional Lightweight Desktop GUI**: `refdl gui` launches an offline single-file SPA (`FastAPI` + `SSE` + bundled Alpine.js, EN/中文 toggle) inside a `pywebview` window (or `--headless-server` for any browser) with live progress and HITL takeover controls.

## Installation

Works on **Windows, macOS, and Linux** (Python 3.11+). Zotero, Clash, and institutional SSO are all optional.

```bash
git clone https://github.com/ltczding-gif/ref-downloader.git
cd ref-downloader

# Core CLI (minimal install)
pip install -e .

# Install a Playwright browser (Edge on Windows/macOS, or Chromium on Linux/macOS)
playwright install msedge      # or: playwright install chromium

# Optional extras
pip install -e ".[gui]"        # Desktop GUI (FastAPI + uvicorn + pywebview)
pip install -e ".[cloak]"      # Optional stealth backend for Cloudflare/Radware-heavy sites
pip install -e ".[dev]"        # Contributor test dependencies (pytest + FastAPI test client)

# Configure your Crossref polite-pool email (and optional Zotero/institution settings)
cp skills/ref-downloader/config.example.toml skills/ref-downloader/config.local.toml
```

> You can also set `REF_DOWNLOADER_MAILTO="you@example.org"` instead of creating `config.local.toml`.

## Quick Start (`refdl` CLI)

You can invoke the CLI as `refdl` or `python -m ref_downloader`:

```bash
# Verify environment, browser, proxy settings, APIs, and optional Zotero DB
refdl doctor

# Mode A: download all references of a paper (DOI or local PDF)
refdl run 10.1021/jacs.5c05017 --yes --auto
refdl run "path/to/paper.pdf" --layout split-si

# Mode B: BibTeX / RIS / Zotero collection / PDF directory
refdl run refs.bib --zotero-dedup skip
refdl run --zotero-collection "My Collection"
refdl run --pdf-dir ./papers --single

# Granular pipeline commands
refdl extract 10.1021/jacs.5c05017
refdl validate jacs.5c05017
refdl download jacs.5c05017 --browser auto
refdl retry jacs.5c05017 --failed-only
refdl status jacs.5c05017
refdl export jacs.5c05017 --format zotero-rdf,bib,ris,md,json

# Launch interactive desktop GUI (or --headless-server for browser access)
refdl gui
```

All subcommands support `--config <path>` and `--json`. Backward-compatible skill wrappers in `skills/ref-downloader/scripts/` continue to work identically.

## Install as an Agent Skill

`skills/ref-downloader/` is packaged as a portable Agent Skill (`SKILL.md` + `config.example.toml` + `references/` + `scripts/`):

```bash
# 1. Install the Python package once
pip install git+https://github.com/ltczding-gif/ref-downloader.git
playwright install chromium   # or: playwright install msedge

# 2. Copy the portable skill folder to your coding agent's skills directory
cp -r skills/ref-downloader ~/.claude/skills/ref-downloader   # Claude Code
# or ~/.codex/skills/ref-downloader                           # Codex
# or ~/.agents/skills/ref-downloader                          # Universal Agent Skills directory
```

## Documentation

- [Architecture & Package Layout](docs/architecture.md)
- [Supported Publishers & 9 Platform Adapters](docs/SUPPORTED_PUBLISHERS.md)
- [Optional Clash / Mihomo Campus-Network Bypass Guide](docs/CLASH_BYPASS.md)
- [v0.5.0 Release Verification & Benchmarks](docs/benchmarks/v0.5.0-verification-report.md)
- [Agent Skill Runbook](skills/ref-downloader/SKILL.md)
- [Contributing](CONTRIBUTING.md) · [Security Notes](SECURITY.md) · [Changelog](CHANGELOG.md)

## License

The project code is available under the [MIT license](LICENSE). The GUI includes [Alpine.js 3.14.8](src/ref_downloader/gui/static/alpine.LICENSE.md) under its own MIT license.

[PyMuPDF](https://pymupdf.readthedocs.io/en/latest/about.html#license-and-copyright) is installed separately under the AGPL or a commercial license. Check those terms before distributing a combined application or running it as a service.
