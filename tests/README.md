# Testing

`ref-downloader` uses a two-layer test strategy:

1. **Offline `pytest` suite** — fast, deterministic, zero network or live browser dependency. Run on every PR.
2. **Optional live multi-publisher benchmark / smoke check** — validates live publisher pages and OA routes in an isolated temporary directory.

## Offline `pytest` Suite

```bash
pip install -e ".[dev]"
python -m pytest tests/ -v
```

### Coverage Overview

| Test Module | What It Covers |
|---|---|
| `test_config.py`, `test_m1_config.py` | Layered TOML + env loading, priority order, malformed TOML handling, atomic `save_local_config()` |
| `test_m1_events_state.py`, `test_m1_models.py` | Non-blocking `EventBus`, SQLite WAL `RunStore`, atomic CSV/file staging, DOI canonicalization, circuit breakers |
| `test_m1_network.py` | Publisher direct-bypass matching, `NO_PROXY`, `--proxy-bypass-list`, `api_proxy` & SOCKS guard |
| `test_m1_registry_hygiene.py`, `test_validate_refs.py` | Crossref `member_id`, DOI prefix & anti-hijack journal classification, 9 platform families, Clash YAML parity, AST undefined-name check, zero-PII hygiene guard |
| `test_m2_pipeline_export.py` | Mode A/B input parsing (`.bib`, `.ris`, `.txt`/`.csv`, arXiv/PMID/S2), extraction cascade, OA fast lane, Zotero dedup & RDF export, BibTeX/RIS/JSON/Markdown exports |
| `test_m3_engine.py` | Direct PDF fallthrough, CDP capture wait loop, full-DOM barrier inspection, multi-SI capture & SHA256 dedup, dual-backend session routing, `RunController` round-robin & circuit breaker |
| `test_m4_cli_gui.py` | Unified `refdl` CLI (all 9 subcommands + `--json`), thin skill wrappers, FastAPI REST + SSE + zero-CDN SPA + `pywebview` launcher |
| `test_concurrency_and_validation.py` | Concurrent `EventBus`/`RunStore`/config writes, SICI/Unicode DOI edge cases, `/api/open-path` traversal guard, strict API validation, HITL SSE contract |
| `test_v050_regressions.py` | Zotero linked `attachments:` & `prefs.js` auto-detection, SI token-boundary detection, MDPI/RSC/Elsevier/OJS/Magtech regressions, `python -m ref_downloader`, macOS/Linux fallbacks |
| `test_run_ref_downloader.py` | Wrapper `looks_like_doi` and cross-platform project-name sanitization |

## Clean-Room & Live Smoke Testing

### Empty-config / stranger check

Verify the CLI works cleanly with zero `config.local.toml`, zero Zotero, and zero Clash:

```bash
REF_DOWNLOADER_CONFIG=/tmp/empty.toml refdl doctor --offline --json
python -m ref_downloader --help
```

### Per-publisher live smoke test

```bash
refdl run <SAMPLE_DOI> --single --output-dir test_smoke
```

Inspect `test_smoke/<project>/runs/<timestamp>/events.jsonl`, then remove `test_smoke/`.

### Reproducible multi-publisher live benchmark

```bash
python benchmarks/run_live_benchmark.py --mailto you@example.org --out benchmarks/results/local-bench.md
```

This runs sequentially inside a temporary directory with clean built-in defaults (never reading your personal `config.local.toml` unless `--config` is passed).
