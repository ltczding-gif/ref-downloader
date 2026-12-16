# Supported Publishers & Platform Adapters (v0.5.0)

`ref-downloader` combines **Crossref `member_id` mapping**, **50+ DOI prefix mappings (`PUBLISHER_MAP`)**, **exact normalized `JOURNAL_PUBLISHER_MAP` matching** (eliminating substring hijacking on *National Science Review*, *Science China*, *Condensed Matter*, and *Electrochemistry*), **universal `<meta name="citation_pdf_url">` / JSON-LD discovery**, and **9 platform fingerprint adapters**.

## 9 Platform Fingerprint Adapters

| # | Platform Adapter | Module | Covered Publishers / DOI Prefixes | Notes |
|---|---|---|---|---|
| 1 | **Silverchair** | `publishers/silverchair.py` | ACS (`10.1021`), OUP (`10.1093`), AIP (`10.1063`), AVS (`10.1116`), SPIE (`10.1117`), ASME (`10.1115`), Optica/OSA (`10.1364`) | Handles ACS 2026 `/article-pdf/` DOM links, AIP/AVS `请稍候` loading pages, OUP fulltext PDFs |
| 2 | **Atypon / Literatum** | `publishers/atypon.py` | Wiley (`10.1002`, `10.1111`, `10.1029`), SAGE (`10.1177`), Taylor & Francis (`10.1080`), ACM (`10.1145`), ASCE (`10.1061`), CCS (`10.31635`), Science (`10.1126`), PNAS (`10.1073`) | Wiley `pdfdirect` + viewer fallback, Science viewer race guard, CCS SI asset capture |
| 3 | **ScienceDirect / Cell** | `publishers/elsevier.py` | Elsevier (`10.1016`), Cell Press, Lancet, KeAi | Popup state machine, crasolve shell recovery, DOM-first SI + `.pdf`-before-`.mp4` probe + whitelisted download-all |
| 4 | **SpringerNature** | `publishers/springer.py` | Nature (`10.1038`), Springer (`10.1007`, `10.1147`), BMC (`10.1186`), Palgrave (`10.1057`) | Direct `/content/pdf/` & `/articles/*.pdf` routes + SI extraction |
| 5 | **IOPscience** | `publishers/iop.py` | IOP (`10.1088`, `10.1143`), ECS (`10.1149`), AAS (`10.3847`) | Barrier-aware IOP/ECS PDF & Radware detection |
| 6 | **IEEE Xplore** | `publishers/ieee.py` | IEEE (`10.1109`) | Extracts `stampPDF/getPDF.jsp` iframe PDF source |
| 7 | **OA / Preprint Direct** | `publishers/oa_preprints.py` | arXiv (`10.48550`), bioRxiv/medRxiv (`10.1101`), ChemRxiv (`10.26434`), MDPI (`10.3390`), Frontiers (`10.3389`), PLOS (`10.1371`), eLife (`10.7554`), Beilstein (`10.3762`), PMC, Zenodo (`10.5281`) | Covered by zero-browser OA fast lane (Tier 0/3) + browser fallback |
| 8 | **OJS & Chinese Platforms** | `publishers/ojs_cn.py` | SciEngine (`10.1360`), Magtech (`10.6023`, `10.3866`), OJS, ECSJ (`10.5796`), CSJ (`10.1246`) | Supports domestic/JaLC DOIs via DataCite & `doi.org` CSL-JSON validation |
| 9 | **Generic Meta / Longtail** | `publishers/longtail.py` | RSC (`10.1039`), CUP (`10.1017`), De Gruyter (`10.1515`), World Scientific (`10.1142`), KPS (`10.3938`), Annual Reviews (`10.1146`), APS (`10.1103`), Royal Society (`10.1098`) | Fixed RSC decade URLs (`a`=1990s..`e`=2030s), expanded `APS_JOURNAL_SLUGS` + `/supplemental/` SI |

## Multi-File SI & Integrity Guards

- Captures up to 10 distinct SI assets per reference (`{stem}_SI.pdf`, `{stem}_SI_2.xlsx`, ...).
- Rejects promotional/ad PDFs (`wileychem`, `微信公众号`, `preview.pdf`, etc.), corrupt PDFs (PyMuPDF open check), and SI files whose SHA256 matches the main PDF (`duplicate_of_main_pdf`).
