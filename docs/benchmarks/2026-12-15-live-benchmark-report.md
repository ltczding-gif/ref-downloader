# `ref-downloader` v0.5.0 Paper-by-Paper Live Multi-Publisher Benchmark Report

- **Date**: 2026-12-15
- **Application**: `RefDownloader 0.5.0` (Python `3.11+`, Playwright)
- **Observation Methodology**: **Sequential paper-by-paper execution** (`1` reference per isolated `RunController` run, capturing full `EventBus` / `events.jsonl` trace and exact barrier/root-cause outcome in `<LOCAL_TEMP>`)
- **Crossref Polite Mailto**: `refdl-bench@example.org`

---

## 1. Environment & Proxy-Bypass Baseline

| Check | Observed Value |
| :--- | :--- |
| Browser Profile | Isolated `<LOCAL_TEMP>` profile (daily browser untouched) |
| Optional CloakBrowser Installed | `False` (baseline without stealth plugin) |
| GUI Stack Ready (`pywebview` + FastAPI) | `True` |
| Publisher Direct-Bypass Enabled | `True` (`DEFAULT_PUBLISHER_BYPASS_DOMAINS`, apex + wildcard Chromium rules, `NO_PROXY`) |

> **Optional Proxy-Bypass Note**: Application-level `trust_env=False, proxy=None` and Chromium `--proxy-bypass-list` bypass HTTP proxies cleanly for academic publisher domains while metadata APIs follow `[network].api_proxy`. Users running a TUN-mode proxy (such as Mihomo/Clash TUN) can also apply `docs/clash/ref-downloader-academic-direct.yaml` (see `docs/CLASH_BYPASS.md`).

---

## 2. Multi-Source Extraction & Multi-Registry Validation

### 2.1 Reference Extraction Cascade (`10.1038/s41467-020-18964-x`)

- **Sources used**: `crossref`
- **Total extracted**: `50` (`49` with DOI, `1` without DOI)
- **Elapsed time**: `0.98s`

### 2.2 Multi-Registry Lookup Verification (Crossref, OpenAlex, DataCite, doi.org CSL-JSON)

| Registry | Probe DOI | Direct API Hit | Latency (ms) | Cascade Source | Title Parsed |
| :--- | :--- | :---: | :---: | :--- | :---: |
| Crossref | `10.1021/jacs.0c09100` | `True` | 885.3 | `crossref` | `True` |
| OpenAlex | `10.48550/arXiv.1706.03762` | `True` | 804.4 | `openalex` | `True` |
| DataCite | `10.5281/zenodo.25224775` | `True` | 1445.9 | `datacite` | `True` |
| doi.org CSL-JSON | `10.1360/sspma-2022-0260` | `True` | 2014.7 | `crossref` | `True` |

### 2.3 Curated 18-DOI Validation & OA Enrichment (`28.01s`)

- **Verified**: `18/18` | **Failed**: `0` | **No DOI**: `0`

---

## 3. Direct vs Optional Local Proxy Routing Probe

| Endpoint | Class | `should_bypass_proxy` | Direct Status | Direct (ms) | Optional Proxy Status | Optional Proxy (ms) |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| ACS | `publisher` | `True` | `200` | 1553.7 | `200` | 2346.3 |
| RSC | `publisher` | `True` | `200` | 4350.1 | `200` | 4998.3 |
| Elsevier | `publisher` | `True` | `403` (http_403) | 3651.4 | `403` (http_403) | 2534.3 |
| Wiley | `publisher` | `True` | `403` (http_403) | 592.8 | `403` (http_403) | 987.8 |
| Nature/Springer | `publisher` | `True` | `200` | 4850.8 | `200` | 5346.8 |
| SpringerLink | `publisher` | `True` | `200` | 4040.8 | `200` | 4738.8 |
| IOPscience | `publisher` | `True` | `200` | 1075.2 | `200` | 1316.5 |
| IEEE Xplore | `publisher` | `True` | `202` | 909.8 | `202` | 1216.7 |
| OUP Academic | `publisher` | `True` | `200` | 2444.4 | `200` | 3074.2 |
| APS Journals | `publisher` | `True` | `200` | 3297.7 | `200` | 4513.3 |
| Crossref API | `metadata_api` | `False` | `200` | 2965.4 | `200` | 3616.3 |
| OpenAlex API | `metadata_api` | `False` | `429` (http_429) | 572.8 | `429` (http_429) | 1098.7 |

- **Publisher HTTP reachability summary**: Direct (`proxy=None`): `8/10` HTTP `<400`; Optional Local Proxy: `8/10` HTTP `<400`.

---

## 4. Paper-by-Paper Sequential Live Observation & Outcome Tally

### 4.1 Outcome Category Tally

| Outcome Category | Count | Share | Meaning |
| :--- | :---: | :---: | :--- |
| `OA_SUCCESS` | 13 | 72.2% | Captured via zero-browser OA Fast Lane + PyMuPDF verified |
| `BROWSER_SUCCESS` | 2 | 11.1% | Captured via browser adapter/navigation + PyMuPDF verified |
| `HUMAN_VERIFICATION_REQUIRED` | 3 | 16.7% | Blocked by human/bot challenge (Cloudflare, Radware, Security Verification, 403) |
| `SSO_LOGIN_REQUIRED` | 0 | 0.0% | Institutional subscription paywall / SSO login required |
| `GENUINE_DEFECT` | 0 | 0.0% | Unexpected code, selector, URL, SI, or verification failure |
| **Total Observed Papers** | **18** | **100.0%** | **Main PDF captured: 15/18; SI papers: 5 (20 files)** |

### 4.2 Per-Paper Outcome Summary

| # | DOI | Publisher | Group | Outcome Category | Root Cause / Route | Size (KB) | Pages | SI Outcome | Time (s) |
| :---: | :--- | :--- | :--- | :--- | :--- | :---: | :---: | :--- | :---: |
| 1 | `10.48550/arxiv.1706.03762` | `arxiv` | OA/Preprint | `OA_SUCCESS` | `tier0:arxiv` | 2163.3 | 15 | `SI_NONE_FOUND` | 5.93 |
| 2 | `10.1371/journal.pone.0123456` | `plos` | OA/Gold | `OA_SUCCESS` | `tier0:plos` | 490.6 | 31 | `SI_CAPTURED (2 file(s))` | 42.19 |
| 3 | `10.3390/catal11020254` | `mdpi` | OA/Gold | `OA_SUCCESS` | `tier4:crossref_tdm` | 3886.7 | 10 | `SI_NONE_FOUND` | 12.79 |
| 4 | `10.3389/fchem.2020.00441` | `frontiers` | OA/Gold | `OA_SUCCESS` | `tier0:frontiers` | 1060.4 | 11 | `SI_NONE_FOUND` | 10.74 |
| 5 | `10.1038/s41467-020-18964-x` | `nature` | OA/Multi-SI | `OA_SUCCESS` | `tier0:gold_oa` | 2549.7 | 12 | `SI_CAPTURED (6 file(s))` | 57.87 |
| 6 | `10.1038/s41467-021-24455-4` | `nature` | OA/Multi-SI | `OA_SUCCESS` | `tier0:gold_oa` | 8599.8 | 16 | `SI_CAPTURED (9 file(s))` | 34.15 |
| 7 | `10.3762/bjoc.16.178` | `beilstein` | OA/Gold | `OA_SUCCESS` | `tier4:crossref_tdm` | 3211.8 | 11 | `SI_CAPTURED (1 file(s))` | 38.95 |
| 8 | `10.1101/2020.03.11.987958` | `biorxiv` | OA/Preprint | `BROWSER_SUCCESS` | `backend=edge` | 2809.9 | 24 | `SI_NONE_FOUND` | 56.48 |
| 9 | `10.26434/chemrxiv.15000484/v1` | `chemrxiv` | OA/Preprint | `HUMAN_VERIFICATION_REQUIRED` | `manual_pending (captcha_timeout)` | 0.0 | 0 | `SI_SKIPPED_MAIN_BLOCKED` | 11.76 |
| 10 | `10.1093/nsr/nwaa215` | `oup` | Campus/OA-Hybrid | `OA_SUCCESS` | `tier1:openalex` | 1380.9 | 9 | `SI_NONE_FOUND` | 11.71 |
| 11 | `10.1021/jacs.0c09100` | `acs` | Campus/Subscription | `OA_SUCCESS` | `tier4:crossref_tdm` | 548.0 | 2 | `SI_NONE_FOUND` | 13.97 |
| 12 | `10.1016/j.joule.2020.05.015` | `elsevier` | Campus/Subscription | `HUMAN_VERIFICATION_REQUIRED` | `manual_pending (radware_bot_manager)` | 0.0 | 0 | `SI_SKIPPED_MAIN_BLOCKED` | 18.05 |
| 13 | `10.1002/anie.201916578` | `wiley` | Campus/Subscription | `HUMAN_VERIFICATION_REQUIRED` | `manual_pending (captcha_timeout)` | 0.0 | 0 | `SI_SKIPPED_MAIN_BLOCKED` | 14.45 |
| 14 | `10.1039/d5qo01181g` | `rsc` | Campus/Subscription | `BROWSER_SUCCESS` | `backend=edge` | 1769.9 | 7 | `SI_CAPTURED (2 file(s))` | 24.76 |
| 15 | `10.1007/s10586-023-04231-3` | `springer` | Campus/Subscription | `OA_SUCCESS` | `tier4:crossref_tdm` | 1813.5 | 22 | `SI_NONE_FOUND` | 20.86 |
| 16 | `10.1088/1361-6528/ab8d6c` | `iop` | Campus/Subscription | `OA_SUCCESS` | `tier1:openalex` | 1979.4 | 10 | `SI_NONE_FOUND` | 8.86 |
| 17 | `10.1109/5.726791` | `ieee` | Campus/Subscription | `OA_SUCCESS` | `tier1:openalex` | 937.9 | 48 | `SI_NONE_FOUND` | 10.16 |
| 18 | `10.1103/physrevlett.116.061102` | `aps` | Campus/Subscription | `OA_SUCCESS` | `tier1:openalex` | 842.5 | 16 | `SI_HUMAN_VERIFICATION (manual_pending (captcha_timeout))` | 9.71 |

### 4.3 Per-Paper Execution Traces (Actual Observed Flow)

- **[01] `10.48550/arxiv.1706.03762` (`arxiv`)** — `OA_SUCCESS` (`tier0:arxiv`)
  - Trace: `oa_fast_lane.download=downloaded(tier0:arxiv) -> si.article_open=start -> si.expand_disclosure=no_match(pub=arxiv pass=1 | ) -> si.expand_disclosure=no_match(pub=arxiv pass=2 | )`
- **[02] `10.1371/journal.pone.0123456` (`plos`)** — `OA_SUCCESS` (`tier0:plos`) | SI files: .pdf (55 KB), .pdf (43 KB) | Main-PDF SHA256 dup: `False`
  - Trace: `oa_fast_lane.download=downloaded(tier0:plos) -> si.article_open=start -> si.direct_start=start(allow_navigation=True) -> si.ctx.request.get=http_200(application/pdf) -> si.ctx.request.get=downloaded(55 KB) -> si.direct_start=start(allow_navigation=True) -> si.ctx.request.get=http_200(application/pdf) -> si.ctx.request.get=downloaded(43 KB) -> si.asset_start=start(.s001) -> si.asset_current_page_click=clicked -> ... -> si.asset_request.get=downloaded(.s002 43 KB) -> si.si_dedup=rejected_duplicate(02_Schüle2015_PLOSONE_SI_3.s002)`
- **[03] `10.3390/catal11020254` (`mdpi`)** — `OA_SUCCESS` (`tier4:crossref_tdm`)
  - Trace: `oa_fast_lane.download=downloaded(tier4:crossref_tdm) -> si.article_open=start -> si.expand_disclosure=no_match(pub=mdpi pass=1 | ) -> si.expand_disclosure=no_match(pub=mdpi pass=2 | )`
- **[04] `10.3389/fchem.2020.00441` (`frontiers`)** — `OA_SUCCESS` (`tier0:frontiers`)
  - Trace: `oa_fast_lane.download=downloaded(tier0:frontiers) -> si.article_open=start -> si.expand_disclosure=no_match(pub=frontiers pass=1 | ) -> si.expand_disclosure=no_match(pub=frontiers pass=2 | )`
- **[05] `10.1038/s41467-020-18964-x` (`nature`)** — `OA_SUCCESS` (`tier0:gold_oa`) | SI files: .pdf (17467 KB), .pdf (218 KB), .pdf (78 KB), .pdf (86 KB), .pdf (10405 KB), .mov (42985 KB) | Main-PDF SHA256 dup: `False`
  - Trace: `oa_fast_lane.download=downloaded(tier0:gold_oa) -> si.article_open=start -> si.direct_start=start(allow_navigation=True) -> si.ctx.request.get=http_200(application/pdf) -> si.ctx.request.get=downloaded(17467 KB) -> si.direct_start=start(allow_navigation=True) -> si.ctx.request.get=http_200(application/pdf) -> si.ctx.request.get=downloaded(218 KB) -> si.direct_start=start(allow_navigation=True) -> si.ctx.request.get=http_200(application/pdf) -> ... -> si.asset_current_page_click=clicked -> si.asset_current_page_click=downloaded(.mov 42985 KB)`
- **[06] `10.1038/s41467-021-24455-4` (`nature`)** — `OA_SUCCESS` (`tier0:gold_oa`) | SI files: .pdf (2782 KB), .pdf (585 KB), .pdf (42 KB), .pdf (291 KB), .mov (27540 KB), .mov (14683 KB), .mov (16323 KB), .mov (15460 KB), .mov (11168 KB) | Main-PDF SHA256 dup: `False`
  - Trace: `oa_fast_lane.download=downloaded(tier0:gold_oa) -> si.article_open=start -> si.direct_start=start(allow_navigation=True) -> si.ctx.request.get=http_200(application/pdf) -> si.ctx.request.get=downloaded(2782 KB) -> si.direct_start=start(allow_navigation=True) -> si.ctx.request.get=http_200(application/pdf) -> si.ctx.request.get=downloaded(585 KB) -> si.direct_start=start(allow_navigation=True) -> si.ctx.request.get=http_200(application/pdf) -> ... -> si.asset_current_page_click=clicked -> si.asset_current_page_click=downloaded(.mov 11168 KB)`
- **[07] `10.3762/bjoc.16.178` (`beilstein`)** — `OA_SUCCESS` (`tier4:crossref_tdm`) | SI files: .pdf (7264 KB) | Main-PDF SHA256 dup: `False`
  - Trace: `oa_fast_lane.download=downloaded(tier4:crossref_tdm) -> si.article_open=start -> si.direct_start=start(allow_navigation=True) -> si.ctx.request.get=http_200(application/pdf) -> si.ctx.request.get=downloaded(7264 KB)`
- **[08] `10.1101/2020.03.11.987958` (`biorxiv`)** — `BROWSER_SUCCESS` (`backend=edge`)
  - Trace: `oa_fast_lane.fallback=browser_needed(http_403) -> main_pdf.direct_start=start(allow_navigation=True) -> main_pdf.ctx.request.get=http_429(text/html; charset=UTF-8) -> main_pdf.page.goto=failed_auto(Page.goto: Timeout 10000ms exceeded. Call log:   - navigatin) -> main_pdf.cdp_response=candidate(application/pdf) -> main_pdf.cdp_response_body=failed_auto(too_small) -> main_pdf.viewer_fetch=start -> main_pdf.viewer_ctx_request=http_429(text/html; charset=UTF-8) -> main_pdf.cdp_response=candidate(application/pdf) -> main_pdf.viewer_fetch=downloaded(2809 KB) -> ... -> si.expand_disclosure=no_match(pub=biorxiv pass=1 | ) -> si.expand_disclosure=no_match(pub=biorxiv pass=2 | )`
- **[09] `10.26434/chemrxiv.15000484/v1` (`chemrxiv`)** — `HUMAN_VERIFICATION_REQUIRED` (`manual_pending (captcha_timeout)`)
  - Trace: `oa_fast_lane.fallback=browser_needed(http_403) -> main_pdf.article_open=start(chemrxiv) -> main_pdf.inspect_access_barrier=challenge_wait(cloudflare_challenge_page) -> main_pdf.post_wait_barrier=manual_pending(captcha_timeout) -> main_pdf.preserve_manual_page=manual_pending(captcha_timeout)`
- **[10] `10.1093/nsr/nwaa215` (`oup`)** — `OA_SUCCESS` (`tier1:openalex`)
  - Trace: `oa_fast_lane.download=downloaded(tier1:openalex) -> si.article_open=start -> si.expand_disclosure=no_match(pub=oup pass=1 | )`
- **[11] `10.1021/jacs.0c09100` (`acs`)** — `OA_SUCCESS` (`tier4:crossref_tdm`)
  - Trace: `oa_fast_lane.download=downloaded(tier4:crossref_tdm) -> si.article_open=start -> si.expand_disclosure=no_match(pub=acs pass=1 | )`
- **[12] `10.1016/j.joule.2020.05.015` (`elsevier`)** — `HUMAN_VERIFICATION_REQUIRED` (`manual_pending (radware_bot_manager)`)
  - Trace: `oa_fast_lane.fallback=browser_needed(http_403) -> main_pdf.elsevier_start=start(elsevier) -> main_pdf.article_open=reuse_current_page(elsevier) -> main_pdf.inspect_access_barrier=manual_pending(radware_bot_manager) -> main_pdf.preserve_manual_page=manual_pending(radware_bot_manager)`
- **[13] `10.1002/anie.201916578` (`wiley`)** — `HUMAN_VERIFICATION_REQUIRED` (`manual_pending (captcha_timeout)`)
  - Trace: `oa_fast_lane.fallback=browser_needed(http_403) -> main_pdf.direct_start=start(allow_navigation=True) -> main_pdf.ctx.request.get=http_403(text/html; charset=UTF-8) -> main_pdf.cdp_response=candidate(text/html; charset=UTF-8) -> main_pdf.inspect_access_barrier=challenge_wait(cloudflare_challenge_page) -> main_pdf.post_wait_barrier=manual_pending(captcha_timeout) -> main_pdf.preserve_manual_page=manual_pending(captcha_timeout)`
- **[14] `10.1039/d5qo01181g` (`rsc`)** — `BROWSER_SUCCESS` (`backend=edge`) | SI files: .pdf (14364 KB), .cif (808 KB) | Main-PDF SHA256 dup: `False`
  - Trace: `oa_fast_lane.fallback=browser_needed(too_small) -> main_pdf.direct_start=start(allow_navigation=True) -> main_pdf.ctx.request.get=failed_auto(APIRequestContext.get: Max redirect count exceeded Call log:) -> main_pdf.cdp_response=candidate(application/pdf) -> main_pdf.cdp_response_body=failed_auto(too_small) -> main_pdf.viewer_fetch=start -> main_pdf.viewer_ctx_request=http_200(application/pdf) -> main_pdf.viewer_ctx_request=downloaded(1769 KB) -> si.article_open=start -> si.direct_start=start(allow_navigation=True) -> ... -> si.asset_current_page_click=clicked -> si.asset_current_page_click=downloaded(.cif 808 KB)`
- **[15] `10.1007/s10586-023-04231-3` (`springer`)** — `OA_SUCCESS` (`tier4:crossref_tdm`)
  - Trace: `oa_fast_lane.download=downloaded(tier4:crossref_tdm) -> si.article_open=start -> si.expand_disclosure=no_match(pub=springer pass=1 | )`
- **[16] `10.1088/1361-6528/ab8d6c` (`iop`)** — `OA_SUCCESS` (`tier1:openalex`)
  - Trace: `oa_fast_lane.download=downloaded(tier1:openalex) -> si.article_open=start -> si.expand_disclosure=no_match(pub=iop pass=1 | )`
- **[17] `10.1109/5.726791` (`ieee`)** — `OA_SUCCESS` (`tier1:openalex`)
  - Trace: `oa_fast_lane.download=downloaded(tier1:openalex) -> si.article_open=start -> si.expand_disclosure=no_match(pub=ieee pass=1 | ) -> si.expand_disclosure=no_match(pub=ieee pass=2 | )`
- **[18] `10.1103/physrevlett.116.061102` (`aps`)** — `OA_SUCCESS` (`tier1:openalex`)
  - Trace: `oa_fast_lane.download=downloaded(tier1:openalex) -> si.article_open=start -> si.inspect_access_barrier=challenge_wait(cloudflare_challenge_page) -> si.post_wait_barrier=manual_pending(captcha_timeout) -> si.barrier=manual_pending(captcha_timeout) -> si.preserve_manual_page=manual_pending(captcha_timeout)`

### 4.4 Research Export Artifacts Verification

- `zotero_import.rdf`: `218033` bytes
- `manifest.bib`: `25658` bytes
- `manifest.ris`: `27581` bytes
- `manifest.json`: `116559` bytes

---

## 5. Empirical Conclusions

1. **Verified End-to-End Capture**: `15/18` papers downloaded and passed PyMuPDF metadata verification (`13` via zero-browser OA Fast Lane, `2` via isolated Edge browser).
2. **Human Verification & SSO Accounting**: `3` papers explicitly surfaced `HUMAN_VERIFICATION_REQUIRED` (Cloudflare/bot challenge in an unauthenticated isolated Edge profile without `cloakbrowser`), and `0` papers surfaced `SSO_LOGIN_REQUIRED` (subscription paywall).
3. **Genuine Defect Count**: `0` genuine code/engine defects observed in the sequential run.
4. **Multi-SI & SHA256 Dedup**: `5` papers captured `20` supplemental files with `0` main-PDF SHA256 duplicates.
