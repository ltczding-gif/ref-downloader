# Agent Runbook — Detailed Pipeline & Troubleshooting (v0.5.0)

> Expanded reference companion to [../SKILL.md](../SKILL.md): step-by-step Mode A & Mode B execution, crash-safe recovery, publisher extension, and troubleshooting.

`<SKILL_DIR>` = this skill's directory (`skills/ref-downloader` in source, or `~/.claude/skills/ref-downloader` / `~/.codex/skills/ref-downloader` / `~/.agents/skills/ref-downloader` after standalone install).  
All commands assume `ref-downloader` is installed (`pip install git+https://github.com/ltczding-gif/ref-downloader.git` or `pip install -e .`) and a Playwright browser is available (`playwright install msedge` or `playwright install chromium`).

---

## End-to-End Flow

```text
Input: DOI / PDF (Mode A)  OR  .bib / .ris / .txt / .csv / arXiv / PMID / S2 / Zotero / PDF dir (Mode B)
        │
        ▼
Step 1  Preflight (`refdl doctor --offline --json`)
        │
        ▼
Step 2  Extract (`refdl extract ...`)  ──▶  <project_dir>/refs_raw.json
        │  Mode A cascade: Crossref → OpenAlex → Semantic Scholar → OpenCitations → GROBID/PyMuPDF
        │  Mode B parser:  canonicalize Step-0 DOIs, normalize arXiv/PMID/S2, read BibTeX/RIS/Zotero/PDFs
        ▼
Step 3  Validate (`refdl validate <project_dir>`)  ──▶  refs_validated.json
        │  Multi-registry cascade: Crossref → OpenAlex → DataCite → doi.org CSL-JSON + OA enrichment
        ▼
Step 4  Download (`refdl download <project_dir>`)
        │  1. Optional Zotero SQLite read-only dedup (`--zotero-dedup`)
        │  2. Zero-browser 5-tier OA Fast Lane (PyMuPDF page-1/2 verified)
        │  3. Isolated browser session (Edge / Playwright Chromium fallback / optional CloakBrowser)
        │     with cross-publisher round-robin, circuit breakers, and multi-file SI capture
        ▼
Step 5  Inspect & Export (`refdl status`, `refdl retry`, `refdl export`)
```

---

## Step 1 — Preflight & Input Resolution

Run non-destructive diagnostics first:

```bash
refdl doctor --offline --json
```

Verify:
- `python.ok` is `true` (Python 3.11+)
- `playwright.installed` is `true`
- `[crossref].mailto` is set (or `REF_DOWNLOADER_MAILTO` is exported)
- **No need to close daily Edge windows**: v0.5.0 defaults to an isolated browser profile (`%LOCALAPPDATA%\ref-downloader\edge-profile` on Windows, `~/.local/share/ref-downloader/edge-profile` on macOS/Linux). Only ask the user to close Edge if they explicitly enabled `--use-default-edge-profile` or `[browser].use_default_edge_profile = true`.

### Resolving a Local PDF to a Parent DOI (Mode A)

`refdl extract path/to/paper.pdf` and `refdl run path/to/paper.pdf` automatically resolve the parent DOI using:
1. Optional Zotero SQLite read-only snapshot (if `[zotero].db_path` is configured — copied safely inside a `tempfile.TemporaryDirectory` and opened `?mode=ro`).
2. Local PyMuPDF (`fitz`) page 1–3 DOI scan.

If both fail, ask the user for the parent DOI (`10.xxxx/...`).

---

## Step 2 — Extract (`refs_raw.json`)

```bash
# Mode A: extract references of a paper (DOI or PDF)
refdl extract 10.1021/jacs.5c05017 --yes --json
refdl extract "path/to/paper.pdf" --yes --json

# Mode B: custom batch
refdl extract refs.bib --mode b --yes --json
refdl extract --zotero-collection "My Collection" --yes --json
refdl extract --pdf-dir ./papers --single --yes --json
```

If an existing `refs_raw.json` is present, omit `--yes` to reuse it incrementally or pass `--yes` to regenerate.

---

## Step 3 — Validate (`refs_validated.json`)

```bash
refdl validate <PROJECT_DIR_OR_NAME> --json
```

`validate` enriches each reference through **Crossref → OpenAlex → DataCite → `doi.org` CSL-JSON**, classifies publishers via Crossref `member_id`, DOI prefix (`PUBLISHER_MAP`), and exact normalized journal names (`JOURNAL_PUBLISHER_MAP`), and optionally caches OA metadata (disable with `--no-oa`).

### Adding an Unknown Publisher Prefix (Contributors)

If `refs_validated.json` reports `publisher == "unknown"` for a known publisher prefix:
- In a source checkout, update `PUBLISHER_MAP` / `PLATFORM_MAP` in `src/ref_downloader/publishers/registry.py` (and URL/selector templates in `src/ref_downloader/publishers/urls.py` if needed), then re-run `refdl validate <PROJECT_DIR>`.
- Even without a custom adapter, the universal `<meta name="citation_pdf_url">` / JSON-LD discovery in `publishers/generic.py` handles many standard publisher sites automatically.
- See the [Contributing Guide](https://github.com/ltczding-gif/ref-downloader/blob/main/CONTRIBUTING.md) for the full add-publisher workflow.

---

## Step 4 — Download (`main/` + `si/` + `run_state.sqlite`)

```bash
# Interactive mode (recommended when user can solve CAPTCHAs / SSO in the browser)
refdl download <PROJECT_DIR> --layout split-si --browser auto

# Unattended auto mode (schedules background async retries for transient barriers)
refdl download <PROJECT_DIR> --auto --layout split-si

# Zero-browser OA only
refdl download <PROJECT_DIR> --oa-only

# With optional Zotero deduplication
refdl download <PROJECT_DIR> --zotero-dedup skip
```

Useful flags:
- `--only 1,3,5-8`, `--year 2020-2024`, `--publisher acs,nature` — filter subset of refs
- `--main-only` / `--no-si` — skip supplementary information
- `--si-only` — download SI only for already-downloaded main PDFs
- `--fail-fast` — stop after the first actionable unresolved reference
- `--dry-run` — preview resolved targets without downloading

---

## Step 5 — Inspect Status, Retry & Export

Because v0.5.0 persists state crash-safely in `run_state.sqlite` (SQLite WAL) and writes `download_report.csv` atomically, `refdl status` always reconciles the database with files on disk:

```bash
# Inspect summary and per-ref status
refdl status <PROJECT_DIR> --json

# Retry only failed / manual_pending refs
refdl retry <PROJECT_DIR> --failed-only --browser auto

# Export Zotero RDF, BibTeX, RIS, Markdown report, and JSON manifest
refdl export <PROJECT_DIR> --format zotero-rdf,bib,ris,md,json
```

Key status codes in `download_report.csv`:
- `downloaded (X KB)` — downloaded and validated
- `already_exists` — reused from disk or Zotero dedup
- `manual_pending (...)` — requires human CAPTCHA or institutional SSO sign-in
- `failed (...)` — automatic download failed
- `not_applicable (verified_no_si)` — DOI listed in `[user].verified_no_si_dois`
- `ignored` — DOI listed in `[institution].ignored_access_dois`

Per-run event traces and postmortem summaries are written to:
- `<PROJECT_DIR>/runs/<timestamp>/events.jsonl`
- `<PROJECT_DIR>/runs/<timestamp>/postmortem.md`

---

## Common Issues & Fixes

| Symptom | Resolution |
|---|---|
| `No references found` | Upstream APIs have no deposited reference list. Pass `--pdf-path <paper.pdf>` (or provide the local PDF directly) so local PyMuPDF / optional GROBID extraction runs as fallback. |
| Browser fails to launch | Run `playwright install msedge` or `playwright install chromium`. If `--use-default-edge-profile` is set, close existing Edge windows first (or drop the flag to use the isolated default profile). |
| Many `manual_pending (institutional_login_required)` | Ensure institutional VPN / campus network is active. If using a university SSO portal, add its host/title under `[institution]` in `config.local.toml`. |
| Publishers unreachable behind corporate HTTP proxy | Set `[network].bypass_clash_for_publishers = false` in `config.local.toml` so publisher requests route through your organization's required forward proxy. |
| Campus subscriptions broken while Clash/Mihomo TUN is active | Import `docs/clash/ref-downloader-academic-direct.yaml` (see the [Optional Proxy Bypass Guide](https://github.com/ltczding-gif/ref-downloader/blob/main/docs/CLASH_BYPASS.md)). |
| `WARNING: crossref.mailto is the placeholder` | Set `[crossref].mailto` in `config.local.toml` or export `REF_DOWNLOADER_MAILTO`. |
| `ModuleNotFoundError: No module named 'ref_downloader'` | Install the Python package with `pip install git+https://github.com/ltczding-gif/ref-downloader.git` (or `pip install -e .` in a local clone). |

## See Also

- [../SKILL.md](../SKILL.md) — concise skill entrypoint & quick commands
- [../config.example.toml](../config.example.toml) — complete TOML configuration template
- [README (GitHub)](https://github.com/ltczding-gif/ref-downloader/blob/main/README.md)
- [Supported Publishers (GitHub)](https://github.com/ltczding-gif/ref-downloader/blob/main/docs/SUPPORTED_PUBLISHERS.md)
- [Contributing (GitHub)](https://github.com/ltczding-gif/ref-downloader/blob/main/CONTRIBUTING.md)
