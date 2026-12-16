# Architecture (v0.5.0)

> Design rationale, module boundaries, concurrency model, and persistence guarantees for `ref-downloader`.

## Package Overview (`src/ref_downloader/`)

`ref-downloader` v0.5.0 is organized as a modular cross-platform Python package with thin backward-compatible Agent Skill wrappers in `skills/ref-downloader/scripts/`:

```text
src/ref_downloader/
├── __main__.py        # `python -m ref_downloader` entrypoint
├── config.py          # Layered TOML + env config + atomic save_local_config()
├── models.py          # RefRecord, RunConfig, RunContext, PublisherBreaker, Step-0 DOI helpers
├── network.py         # Dual-path HTTP router (optional direct publisher bypass vs api_proxy)
├── events.py          # Non-blocking EventBus (JSONL writer thread + async SSE fan-out)
├── state.py           # RunStore (SQLite WAL + atomic .part staging + atomic CSV)
├── cli.py             # Unified `refdl` CLI (9 subcommands + --json)
├── pipeline/
│   ├── inputs.py      # Mode A + native Mode B (.bib/.ris/.txt/arXiv/PMID/S2/Zotero/PDF dir)
│   ├── extract.py     # Crossref -> OpenAlex -> S2 -> OpenCitations -> GROBID/PyMuPDF cascade
│   ├── validate.py    # Crossref -> OpenAlex -> DataCite -> doi.org CSL-JSON + OA enrich
│   ├── oa_fast_lane.py# Zero-browser 5-tier OA fetcher + PyMuPDF p1/p2 metadata check
│   └── runner.py      # RunController: Zotero dedup, OA handoff, round-robin, circuit breakers
├── browser/
│   ├── session.py     # Isolated Edge/Chromium profile, CDP attach, lazy Edge <-> Cloak routing
│   ├── barriers.py    # Full-DOM (120 KB) marker inspection, config-driven institution auth
│   ├── capture.py     # Page-scoped listeners, CDP capture, atomic .part PDF/SI validation
│   └── cloak.py       # Optional CloakBrowser stealth Chromium adapter
├── publishers/        # registry.py (zero Playwright) + urls.py + generic.py + 9 platform adapters
├── queues/            # InteractionChannel (CLI/Auto/GUI) + ManualQueueManager + AutoRetry managers
├── zotero/            # Read-only zotero.sqlite dedup/collection reader + zotero_import.rdf export
├── export/            # manifest.bib, manifest.ris, manifest.json, report.md, postmortem.md
└── gui/               # FastAPI + SSE + offline Alpine.js SPA + pywebview / headless launcher
```

## Key Architectural Decisions

1. **Zero-Browser OA Fast Lane First**:
   Before launching Playwright, `oa_fast_lane.py` checks deterministic preprint/Gold OA routes (Tier 0), OpenAlex batch (Tier 1), Unpaywall (Tier 2), Europe PMC (Tier 3), and Semantic Scholar + Crossref TDM (Tier 4). Every OA download is staged to `.part` and verified via PyMuPDF page-1/2 DOI or RapidFuzz title check (`>= 65%`) before promotion.

2. **Optional Direct Publisher Proxy Bypass (`network.py`)**:
   - Designed for users on campus networks who also run a local HTTP proxy (such as Clash / Mihomo). When `[network].bypass_clash_for_publishers = true`, publisher downloads and landing navigations connect directly (`trust_env=False, proxy=None` in `httpx`; `--proxy-bypass-list=<domain;*.domain>` + `NO_PROXY` in browser launches) while metadata/OA APIs honor `[network].api_proxy` (`auto`, `direct`, or explicit proxy URL) with safe fallback if `socksio` is absent.
   - Users without a local proxy experience zero overhead (direct connections automatically). Users behind a mandatory corporate/institutional forward HTTP proxy can set `bypass_clash_for_publishers = false`.
   - `docs/clash/ref-downloader-academic-direct.yaml` provides an optional non-invasive Mihomo/Clash rule-provider for TUN mode.

3. **Cross-Platform Isolated Browser Profile & Lazy Dual-Backend Routing (`browser/session.py`)**:
   - Defaults to an isolated profile (`%LOCALAPPDATA%\ref-downloader\edge-profile` on Windows, `~/.local/share/ref-downloader/edge-profile` on macOS/Linux) so daily browser windows stay open.
   - Uses Microsoft Edge (`channel="msedge"`) when available and gracefully falls back to Playwright's bundled Chromium when Edge is not installed.
   - Lazily switches `edge -> cloak` on Cloudflare/Radware/security verification when optional `cloakbrowser` is installed, and `cloak -> edge` on institutional login redirects (filtering out `[institution].auth_hosts` cookies during transfer).

4. **Crash-Safe Persistence (`state.py` & `events.py`)**:
   - `EventBus` offloads JSONL writes to a background daemon thread so `asyncio` loops never block on file I/O.
   - `RunStore` maintains per-project SQLite WAL (`run_state.sqlite`) and atomically rewrites `download_report.csv` (`.tmp` + `os.replace()`) sorted by `ref_id`.

5. **Optional Lightweight Interactive GUI (`gui/`)**:
   - Main thread runs `pywebview` (WebView2 `edgechromium` with isolated storage on Windows, Cocoa WebKit on macOS, GTK/QT on Linux), or use `refdl gui --headless-server` to open the SPA in any regular browser.
   - A single daemon thread runs `uvicorn` + `RunController` + Playwright on the same event loop (Windows `ProactorEventLoop` on `win32`), with a socket-bind readiness handshake before opening the window.
