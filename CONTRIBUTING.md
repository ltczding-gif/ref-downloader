# Contributing

Thanks for considering a contribution! `ref-downloader` v0.5.0 is organized as a modular Python package under `src/ref_downloader/`, with thin backward-compatible Agent Skill wrappers in `skills/ref-downloader/scripts/` and an offline `pytest` suite under `tests/`.

## Development Setup

```bash
git clone https://github.com/ltczding-gif/ref-downloader.git
cd ref-downloader

# Install core + dev test dependencies (pytest + FastAPI test client)
pip install -e ".[dev]"

# Run the full offline test suite (no network or live browser needed)
python -m pytest tests/ -v
```

## Package Layout (`src/ref_downloader/`)

```text
src/ref_downloader/
├── __main__.py        # `python -m ref_downloader` entrypoint
├── cli.py             # Unified `refdl` CLI (9 subcommands + --json)
├── config.py          # Layered TOML + env config + atomic save_local_config()
├── models.py          # RefRecord, RunConfig, RunContext, PublisherBreaker, DOI helpers
├── network.py         # Direct publisher proxy bypass vs api_proxy router
├── events.py          # Non-blocking EventBus (JSONL writer thread + async SSE)
├── state.py           # RunStore (SQLite WAL + atomic .part staging + atomic CSV)
├── pipeline/          # inputs.py, extract.py, validate.py, oa_fast_lane.py, runner.py
├── browser/           # session.py, barriers.py, capture.py, cloak.py
├── publishers/        # registry.py, urls.py, generic.py + 9 platform adapters
├── queues/            # InteractionChannel, ManualQueueManager, AutoRetry managers
├── zotero/            # Read-only zotero.sqlite dedup/collections + RDF export
├── export/            # bib_ris.py, manifest.py, report.py
└── gui/               # FastAPI + SSE + offline Alpine.js SPA + pywebview launcher
```

See [docs/architecture.md](docs/architecture.md) for concurrency, persistence, and browser routing rationale.

## Adding Support for a New Publisher

Adding a new DOI prefix or platform usually involves three files under `src/ref_downloader/publishers/`:

### 1. `src/ref_downloader/publishers/registry.py`

Add the DOI prefix to `PUBLISHER_MAP` (and Crossref `member_id` to `CROSSREF_MEMBER_MAP` if available):

```python
PUBLISHER_MAP = {
    ...
    "10.XXXX": "your_publisher_key",
}
```

If the publisher fits one of the 9 existing platform adapters (`silverchair`, `atypon`, `elsevier`, `springer`, `iop`, `ieee`, `oa_preprints`, `ojs_cn`, `longtail`), map it in `PLATFORM_MAP` and `PUBLISHER_STRATEGIES`. Avoid bare substring journal matching in `JOURNAL_PUBLISHER_MAP` to prevent cross-journal hijacking.

### 2. `src/ref_downloader/publishers/urls.py`

Add direct-PDF URL templates (`direct_pdf_url`), landing-page URL builders (`article_url`), or PDF CSS selectors (`PDF_SELECTORS`) if the publisher does not expose standard `<meta name="citation_pdf_url">` or JSON-LD tags.

### 3. Platform adapter (`src/ref_downloader/publishers/<platform>.py`)

Only add publisher-specific browser code if the universal `<meta name="citation_pdf_url">` + `generic.py` fallback cannot capture the PDF or SI cleanly.

### 4. Tests & Smoke Verification

1. Add offline unit tests in `tests/` (prefix classification, URL builder, selector/HTML parsing) and run `python -m pytest tests/ -v`.
2. Optionally run a live smoke check on a public/licensed DOI:

```bash
refdl run <SAMPLE_DOI> --single --output-dir test_smoke
```

Inspect `test_smoke/<project>/runs/<timestamp>/events.jsonl` and clean up `test_smoke/` afterward.

## Adding Institutional SSO Patterns

**Never** hardcode your university or institution in source code, tests, or committed docs. Configure it locally in your gitignored `config.local.toml`:

```toml
[institution]
auth_hosts          = ["sso.your-uni.edu"]
auth_url_fragments  = ["oauth", "saml", "shibboleth"]
auth_page_titles    = ["Your University Single Sign-On"]
auth_loading_titles = []
ignored_access_dois = []
```

## Note on AIP / AVS Loading-Page Detection

`auth_loading_titles` in `[institution]` detects organization-specific SSO interstitial pages, while `browser/barriers.py` also includes a publisher-side `"稍候"` check because AIP and AVS literally serve `请稍候` ("Please wait") loading shells regardless of user locale. Please preserve that check — it reflects publisher behavior, not user-specific data.

## Hygiene Rules for PRs

- Keep `config.local.toml` out of git (covered by `.gitignore`).
- Never embed personal paths, emails, library counts, or real university SSO hostnames in code, tests, or docs (enforced by `tests/test_m1_registry_hygiene.py`).
- Keep `src/ref_downloader/publishers/registry.py` free of Playwright imports so validation and CLI tooling stay lightweight.
- When reporting a download bug, use [.github/ISSUE_TEMPLATE/bug-report.md](.github/ISSUE_TEMPLATE/bug-report.md) and redact any institutional URLs from `events.jsonl`.
