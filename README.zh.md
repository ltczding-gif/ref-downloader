# ref-downloader

> **不再花一下午手动追几十篇参考文献 PDF。**  
> 输入一个 DOI、PDF、`.bib`、`.ris` 或 Zotero 合集——自动输出经过校验的主文 PDF、全部 Supporting Information 与 Zotero/Obsidian 清单。

[![Version: 0.5.0](https://img.shields.io/badge/version-0.5.0-blue.svg)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

[English full version](README.md)

> **合规说明**：`ref-downloader` **不是**付费墙绕过工具，仅依赖公开开放获取（OA）API、你合法的机构订阅/浏览器会话，以及透明的人工接管（HITL）验证。

## 核心特性 (v0.5.0)

- **零浏览器 OA 快车道**：启动浏览器前并发拉取 OA 资源（Tier 0 预印本/Gold OA → OpenAlex → Unpaywall → Europe PMC → Semantic Scholar → Crossref TDM），并用 PyMuPDF 校验第 1–2 页 DOI/标题防止错配。
- **Mode A 与原生 Mode B**：Mode A 级联提取单篇论文的全部参考文献（Crossref → OpenAlex → Semantic Scholar → OpenCitations → GROBID/PyMuPDF）；Mode B 原生支持 `.bib`、`.ris`、`.txt`/`.csv`、`arXiv:`、`PMID:`、`S2:`、`--zotero-collection`、`--pdf-dir`、`--single` 及文献检索。
- **9 大平台指纹适配器 + 多文件 SI 捕获**：通用 `<meta name="citation_pdf_url">` / JSON-LD 发现 + Silverchair、Atypon、Elsevier/Cell、SpringerNature、IOPscience、IEEE Xplore、OA/预印本、OJS/中文平台、Longtail 适配器（支持多文件 SI 及主文 SHA256 去重）。
- **隔离浏览器配置与跨平台回退**：默认使用独立持久化目录（Windows 为 `%LOCALAPPDATA%\ref-downloader\edge-profile`，macOS/Linux 为 `~/.local/share/ref-downloader/edge-profile`），无需关闭日常浏览器；优先使用 Microsoft Edge，未安装时自动回退到 Playwright 内置 Chromium，并可选配 CloakBrowser 应对高强度人机校验。
- **可选本地代理 / 校园网直连绕过**：面向同时使用校园网订阅与本地代理（如 Clash / Mihomo）的用户，学术出版商域名可自动直连、元数据 API 按 `[network].api_proxy` 走代理（无代理用户可忽略；详见 [docs/CLASH_BYPASS.md](docs/CLASH_BYPASS.md)）。
- **可选 Zotero 去重、分层目录与多种导出**：支持只读 Zotero SQLite 去重（`--zotero-dedup skip|si-only|link|copy`）、`split-si`（`main/` + `si/`）布局，并可导出 `zotero_import.rdf`、`manifest.bib`、`manifest.ris`、`manifest.json`、`report.md`。
- **可选轻量桌面 GUI**：`refdl gui` 通过 `pywebview` + `FastAPI` + `SSE` + 本地离线 Alpine.js SPA（支持中/英切换）提供 4 步交互界面与 HITL 人工接管卡片，也可使用 `--headless-server` 在任意浏览器访问。

## 安装

支持 **Windows、macOS 与 Linux**（Python 3.11+）。Zotero、Clash 与机构 SSO 均为可选项。

```bash
git clone https://github.com/ltczding-gif/ref-downloader.git
cd ref-downloader

# 核心 CLI（最小安装）
pip install -e .

# 安装 Playwright 浏览器（Windows/macOS 可选 Edge，Linux/macOS 通用 Chromium）
playwright install msedge      # 或: playwright install chromium

# 可选扩展
pip install -e ".[gui]"        # 轻量桌面 GUI (FastAPI + uvicorn + pywebview)
pip install -e ".[cloak]"      # 可选：为 Cloudflare/Radware 重度站点安装 CloakBrowser
pip install -e ".[dev]"        # 开发与离线测试依赖 (pytest + FastAPI 测试客户端)

# 创建本地配置文件并填写 [crossref].mailto
cp skills/ref-downloader/config.example.toml skills/ref-downloader/config.local.toml
```

> 也可以直接设置环境变量 `REF_DOWNLOADER_MAILTO="you@example.org"`，无需手动编辑 `config.local.toml`。

## 快速开始 (`refdl` CLI)

可使用 `refdl` 或 `python -m ref_downloader` 调用：

```bash
# 环境诊断（Python、浏览器、代理配置、API 连通性、可选 Zotero 数据库）
refdl doctor

# Mode A：下载单篇论文的全部参考文献
refdl run 10.1021/jacs.5c05017 --yes --auto
refdl run "path/to/paper.pdf" --layout split-si

# Mode B：BibTeX / RIS / Zotero 合集 / PDF 文件夹
refdl run refs.bib --zotero-dedup skip
refdl run --zotero-collection "My Collection"
refdl run --pdf-dir ./papers --single

# 分步执行与后续导出
refdl extract 10.1021/jacs.5c05017
refdl validate jacs.5c05017
refdl download jacs.5c05017 --browser auto
refdl retry jacs.5c05017 --failed-only
refdl status jacs.5c05017
refdl export jacs.5c05017 --format zotero-rdf,bib,ris,md,json

# 启动轻量桌面 GUI（或附加 --headless-server 在浏览器中打开）
refdl gui
```

所有子命令均支持 `--config <path>` 与 `--json`。`skills/ref-downloader/scripts/` 中的脚本包装器继续保持向后兼容。

## 作为 Agent Skill 安装

`skills/ref-downloader/` 是可独立复制的便携 Agent Skill（包含 `SKILL.md`、`config.example.toml`、`references/` 与 `scripts/`）：

```bash
# 1. 安装 Python 包
pip install git+https://github.com/ltczding-gif/ref-downloader.git
playwright install chromium   # 或: playwright install msedge

# 2. 将 skill 文件夹复制到对应 Agent 的 skills 目录
cp -r skills/ref-downloader ~/.claude/skills/ref-downloader   # Claude Code
# 或 ~/.codex/skills/ref-downloader                           # Codex
# 或 ~/.agents/skills/ref-downloader                          # 通用 Agent Skills 目录
```

## 文档索引

- [架构说明](docs/architecture.md)
- [已支持出版商与 9 大平台适配器](docs/SUPPORTED_PUBLISHERS.md)
- [可选 Clash / Mihomo 校园网直连绕过指南](docs/CLASH_BYPASS.md)
- [v0.5.0 发布验证与基准测试报告](docs/benchmarks/v0.5.0-verification-report.md)
- [Agent Skill 运行手册](skills/ref-downloader/SKILL.md)
- [贡献指南](CONTRIBUTING.md) · [安全说明](SECURITY.md) · [更新日志](CHANGELOG.md)

## License

项目代码采用 [MIT 许可](LICENSE)。图形界面内置的 [Alpine.js 3.14.8](src/ref_downloader/gui/static/alpine.LICENSE.md) 保留其上游 MIT 许可。

单独安装的依赖 [PyMuPDF](https://pymupdf.readthedocs.io/en/latest/about.html#license-and-copyright) 提供 AGPL 和商业许可。打包分发完整应用或部署为网络服务前，请核对相应的许可条款。
