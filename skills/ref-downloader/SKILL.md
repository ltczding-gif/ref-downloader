---
name: ref-downloader
description: >
  Use when the user asks to batch-download academic PDFs with
  ref-downloader — either ALL references of one paper (Mode A: DOI or
  PDF input), OR a custom batch of papers (Mode B: DOI/title/arXiv-PMID/
  BibTeX/RIS/Zotero collection/PDF directory, or abstract query).
---

# Ref Downloader — Agent Runbook (v0.5.0)

> Unified `refdl` / `python -m ref_downloader` CLI + backward-compatible `<SKILL_DIR>/scripts/` wrappers.  
> Full project docs: [README](https://github.com/ltczding-gif/ref-downloader/blob/main/README.md) · [Supported Publishers](https://github.com/ltczding-gif/ref-downloader/blob/main/docs/SUPPORTED_PUBLISHERS.md) · [Optional Proxy Bypass](https://github.com/ltczding-gif/ref-downloader/blob/main/docs/CLASH_BYPASS.md).

`<SKILL_DIR>` = this skill's folder (`skills/ref-downloader` in the repo, or `~/.claude/skills/ref-downloader`, `~/.codex/skills/ref-downloader`, `~/.agents/skills/ref-downloader` when installed standalone).

## Prerequisites (Standalone Skill Install)

```bash
# Install the package (once)
pip install git+https://github.com/ltczding-gif/ref-downloader.git
# Or from a local checkout:
# pip install -e .

# Install a Playwright browser (Edge on Windows/macOS, or Chromium on Linux/macOS)
playwright install msedge      # or: playwright install chromium

# Configure your Crossref polite-pool email (or export REF_DOWNLOADER_MAILTO)
cp "<SKILL_DIR>/config.example.toml" "<SKILL_DIR>/config.local.toml"
export REF_DOWNLOADER_CONFIG="<SKILL_DIR>/config.local.toml"
```

In PowerShell, set `$env:REF_DOWNLOADER_CONFIG = "<SKILL_DIR>/config.local.toml"`.
To select the file for a single command, use `refdl --config "<SKILL_DIR>/config.local.toml" doctor --offline --json`.

## Mode Router

- **Mode A — Reference-list download**: User provides ONE paper (DOI or local PDF) and wants all of its references.
  - CLI: `refdl run <DOI_OR_PDF_PATH>` (or `python "<SKILL_DIR>/scripts/run_ref_downloader.py" <DOI_OR_PDF_PATH>`)
- **Mode B — Custom batch download**: User provides their own batch of papers (DOIs, `.bib`, `.ris`, `.txt`, `.csv`, `arXiv:`, `PMID:`, `S2:`, `--zotero-collection`, `--pdf-dir`, `--single`, or abstract query).
  - CLI: `refdl run <INPUT> --mode b` (or `--zotero-collection NAME` / `--pdf-dir DIR`)

Both modes share:
- **Zero-browser OA fast lane** (Tier 0 preprints/Gold OA → OpenAlex → Unpaywall → Europe PMC → Semantic Scholar → Crossref TDM, verified by PyMuPDF page-1/2 check).
- **9 platform fingerprint adapters** + universal `<meta name="citation_pdf_url">` discovery + multi-file SI capture + main-PDF SHA256 deduplication.
- **Isolated browser profile** (`%LOCALAPPDATA%\ref-downloader\edge-profile` on Windows, `~/.local/share/ref-downloader/edge-profile` on macOS/Linux) with automatic Playwright Chromium fallback and optional lazy Edge ↔ CloakBrowser routing (`--browser auto|edge|cloak`).
- **Optional direct publisher proxy bypass** for campus-network + local-proxy users (`[network].bypass_clash_for_publishers = true`; set `false` if behind a mandatory corporate HTTP proxy).
- **Optional Zotero SQLite dedup** (`--zotero-dedup none|skip|si-only|link|copy`), `split-si` layout, and `zotero_import.rdf` / `manifest.*` exports.

## Quick Commands

```bash
# Mode A: full pipeline for one paper's references
refdl run 10.1021/jacs.5c05017 --yes --auto

# Mode B: BibTeX / RIS / Zotero collection / PDF directory
refdl run papers.bib --layout split-si --zotero-dedup skip
refdl run --zotero-collection "My Collection" --auto
refdl run --pdf-dir ./my_pdfs --single

# Step-by-step & post-run
refdl extract 10.1021/jacs.5c05017 --yes
refdl validate jacs.5c05017
refdl download jacs.5c05017 --browser auto
refdl retry jacs.5c05017 --failed-only
refdl status jacs.5c05017 --json
refdl export jacs.5c05017 --format zotero-rdf,bib,ris,md,json
refdl doctor --json
refdl gui
```

Backward-compatible wrappers in `<SKILL_DIR>/scripts/` (`run_ref_downloader.py`, `extract_refs.py`, `validate_refs.py`, `download_refs.py`) forward directly to the `ref_downloader` package and support `--config <path>`, `--json`, `--yes`, `--auto`, and `--fail-fast`.

## Pre-Flight Checklist

1. **Diagnostics**: Run `refdl doctor --offline --json` (or `refdl doctor`) to verify Python 3.11+, Playwright/browser availability, proxy config, and optional Zotero DB readability.
2. **Crossref polite pool**: Set `[crossref].mailto` in `config.local.toml` (copied from `config.example.toml`) or `REF_DOWNLOADER_MAILTO`.
3. **Browser profile**: By default `ref-downloader` uses an isolated profile so your daily browser windows stay open. Pass `--use-default-edge-profile` or `--cdp-url` only when intentionally attaching to an existing Edge profile.
4. **Optional Clash/Mihomo TUN mode**: Only relevant if you run a TUN-mode proxy on a campus network — import `docs/clash/ref-downloader-academic-direct.yaml` (see the [Optional Proxy Bypass Guide](https://github.com/ltczding-gif/ref-downloader/blob/main/docs/CLASH_BYPASS.md)).

## Output Layout (`split-si` default)

```text
<OUTPUT_DIR>/<PROJECT_NAME>/
├── refs_raw.json
├── refs_validated.json
├── run_state.sqlite          # crash-safe SQLite WAL runtime state
├── download_report.csv       # atomic, ref_id-sorted status CSV
├── main/                     # 01_AuthorYear_Journal.pdf ...
├── si/                       # 01_AuthorYear_Journal_SI.pdf ...
├── zotero_import.rdf         # Zotero RDF with parent + main + all SI attachments
├── manifest.json / .bib / .ris
├── report.md
└── runs/<timestamp>/
    ├── events.jsonl
    └── postmortem.md
```

## See Also

- [references/agent-runbook.md](references/agent-runbook.md) — detailed step-by-step debug & Mode A/B runbook
- [config.example.toml](config.example.toml) — full TOML configuration schema
- [Supported Publishers (GitHub)](https://github.com/ltczding-gif/ref-downloader/blob/main/docs/SUPPORTED_PUBLISHERS.md) — 9 platform adapters & publisher matrix
- [Optional Proxy Bypass Guide (GitHub)](https://github.com/ltczding-gif/ref-downloader/blob/main/docs/CLASH_BYPASS.md) — Clash / Mihomo campus-network bypass guide
