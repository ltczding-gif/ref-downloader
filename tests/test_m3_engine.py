"""Offline tests for P0/P1 engine fixes, publisher adapters, browser capture, queues, and RunController."""

from __future__ import annotations

import asyncio
import base64
import csv
import inspect
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import fitz
import pytest

from ref_downloader.browser import barriers, capture, session
from ref_downloader.config import Config, InstitutionConfig
from ref_downloader.events import EventBus
from ref_downloader.models import RunConfig, RunContext
from ref_downloader.pipeline import runner as runner_mod
from ref_downloader.publishers import elsevier, generic, ieee, urls
from ref_downloader.queues import auto_retry, manual
from ref_downloader.state import STATUS_DOWNLOADED, STATUS_FAILED, STATUS_MANUAL, RunStore


def _make_valid_pdf_bytes(*, marker: str = "Main Article Text", pages: int = 2) -> bytes:
    doc = fitz.open()
    try:
        for i in range(pages):
            p = doc.new_page()
            if i == 0:
                p.insert_text((72, 72), f"{marker}\nDOI: 10.1021/test\nAbstract\nIntroduction")
            else:
                p.insert_text((72, 72), f"Results\nReferences\n{marker}")
        raw = doc.tobytes(deflate=False)
        if len(raw) < 6000:
            pad = b"\n% " + (b"0123456789ABCDEF" * 400) + b"\n"
            raw = raw.replace(b"%%EOF", pad + b"%%EOF")
        return raw
    finally:
        doc.close()


# ── Fake Playwright primitives for offline capture/barrier/runner tests ──────

class _FakeRequestResp:
    def __init__(self, status: int = 200, headers: dict[str, str] | None = None, body: bytes = b"") -> None:
        self.status = status
        self.ok = 200 <= status < 300
        self.headers = headers or {}
        self._body = body

    async def body(self) -> bytes:
        return self._body


class _FakeNetResp:
    def __init__(self, url: str, status: int = 200, headers: dict[str, str] | None = None, body: bytes = b"") -> None:
        self.url = url
        self.status = status
        self.ok = 200 <= status < 300
        self.headers = headers or {}
        self._body = body

    async def body(self) -> bytes:
        return self._body


class _FakeCDPSession:
    def __init__(self, bodies: dict[str, dict[str, Any]] | None = None) -> None:
        self.handlers: dict[str, list[Any]] = {}
        self.bodies = bodies or {}
        self.detached = False

    def on(self, event: str, fn: Any) -> None:
        self.handlers.setdefault(event, []).append(fn)

    def emit(self, event: str, params: dict[str, Any]) -> None:
        for fn in list(self.handlers.get(event, [])):
            fn(params)

    async def send(self, method: str, params: dict[str, Any] | None = None) -> Any:
        if method == "Network.enable":
            return {}
        if method == "Network.getResponseBody":
            rid = (params or {}).get("requestId", "")
            return self.bodies.get(rid, {"body": "", "base64Encoded": False})
        return {}

    async def detach(self) -> None:
        self.detached = True


class _FakePage:
    def __init__(self, url: str = "about:blank", title: str = "Article", html: str = "<html></html>", body_text: str = "") -> None:
        self.url = url
        self._title = title
        self._html = html
        self._body_text = body_text
        self._listeners: dict[str, list[Any]] = {}
        self._closed = False
        self.goto_calls: list[str] = []
        self.brought_to_front = False
        self.on_goto: Any = None
        self.eval_hook: Any = None
        self.context: Any = None

    def is_closed(self) -> bool:
        return self._closed

    async def close(self) -> None:
        self._closed = True

    def on(self, event: str, fn: Any) -> None:
        self._listeners.setdefault(event, []).append(fn)

    def remove_listener(self, event: str, fn: Any) -> None:
        lst = self._listeners.get(event, [])
        if fn in lst:
            lst.remove(fn)

    async def emit_response(self, resp: _FakeNetResp) -> None:
        for fn in list(self._listeners.get("response", [])):
            res = fn(resp)
            if asyncio.iscoroutine(res):
                await res

    async def goto(self, url: str, **kwargs: Any) -> None:
        self.goto_calls.append(url)
        self.url = url
        if self.on_goto is not None:
            res = self.on_goto(self, url)
            if asyncio.iscoroutine(res):
                await res

    async def wait_for_timeout(self, ms: int) -> None:
        await asyncio.sleep(0)

    async def wait_for_load_state(self, state: str = "load", timeout: int = 5000) -> None:
        return None

    async def title(self) -> str:
        return self._title

    async def content(self) -> str:
        return self._html

    async def bring_to_front(self) -> None:
        self.brought_to_front = True

    def locator(self, selector: str) -> Any:
        class _EmptyLoc:
            first = None

            def __init__(self) -> None:
                self.first = self

            async def count(self) -> int:
                return 0

            async def is_visible(self, **kw: Any) -> bool:
                return False

            async def all(self) -> list[Any]:
                return []

        return _EmptyLoc()

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        if self.eval_hook is not None:
            return self.eval_hook(script, arg)
        if "outerHTML" in script:
            return {
                "title": self._title,
                "bodyText": self._body_text[: barriers.BODY_TEXT_SNAPSHOT_MAX_CHARS],
                "html": self._html[: barriers.HTML_SNAPSHOT_MAX_CHARS],
            }
        return {}


class _FakeContext:
    def __init__(self, *, request_get_fn: Any = None, cdp_session: _FakeCDPSession | None = None) -> None:
        self.pages: list[_FakePage] = []
        self._cdp_session = cdp_session or _FakeCDPSession()
        self.ctx_on_called = False

        class _Req:
            def __init__(self, fn: Any) -> None:
                self._fn = fn

            async def get(self, url: str, **kwargs: Any) -> _FakeRequestResp:
                if self._fn is not None:
                    return await self._fn(url, **kwargs)
                return _FakeRequestResp(404)

            async def head(self, url: str, **kwargs: Any) -> _FakeRequestResp:
                return _FakeRequestResp(404)

        self.request = _Req(request_get_fn)

    def on(self, event: str, fn: Any) -> None:
        # P0 regression guard: context-level response listeners must NOT be attached
        if event == "response":
            self.ctx_on_called = True
            raise AssertionError("ctx.on('response') must NOT be used; use page.on('response') instead")

    async def new_page(self) -> _FakePage:
        p = _FakePage()
        p.context = self
        self.pages.append(p)
        return p

    async def new_cdp_session(self, page: _FakePage) -> _FakeCDPSession:
        return self._cdp_session


# ── P0/P1 Regression Tests ───────────────────────────────────────────────────

@pytest.mark.parametrize(
    ("doi", "expected_year", "expected_journal"),
    [
        ("10.1039/c0ee00001a", 2010, "ee"),
        ("10.1039/c1ee00001a", 2011, "ee"),
        ("10.1039/c2ta00001a", 2012, "ta"),
        ("10.1039/c3ee41234a", 2013, "ee"),
        ("10.1039/c4cc00001a", 2014, "cc"),
        ("10.1039/c5nr00001a", 2015, "nr"),
        ("10.1039/c6sc00001a", 2016, "sc"),
        ("10.1039/b912345a", 2009, ""),
        ("10.1039/d4ta00001a", 2024, "ta"),
        ("10.1039/e1cs00001a", 2031, "cs"),
    ],
)
def test_p0_rsc_decade_url_calculation(doi: str, expected_year: int, expected_journal: str):
    parts = urls.rsc_article_parts_from_doi(doi)
    assert parts is not None
    year, j_code, _ = parts
    assert year == expected_year
    assert j_code == expected_journal
    if expected_journal:
        pdf_url = urls.rsc_articlepdf_url_from_doi(doi)
        assert f"/{expected_year}/{expected_journal}/" in (pdf_url or "")


def test_p0_try_direct_pdf_html_fallthrough_and_page_scoped_capture(tmp_path):
    pdf_bytes = _make_valid_pdf_bytes(marker="Fallthrough Success")
    html_trap = b"<!DOCTYPE html><html><body>Loading viewer...</body></html>" * 200

    async def _req_get(url: str, **kw: Any) -> _FakeRequestResp:
        return _FakeRequestResp(200, {"content-type": "application/pdf"}, html_trap)

    ctx = _FakeContext(request_get_fn=_req_get)

    async def _run():
        page = await ctx.new_page()

        async def _on_goto(p: _FakePage, u: str) -> None:
            await p.emit_response(_FakeNetResp(u, 200, {"content-type": "application/pdf"}, pdf_bytes))

        page.on_goto = _on_goto

        # allow_navigation=False must fail cleanly without navigating
        dest_no_nav = tmp_path / "no_nav.pdf"
        res_no_nav = await capture.try_direct_pdf(page, ctx, "https://pubs.acs.org/doi/pdf/10.1021/x", dest_no_nav, allow_navigation=False)
        assert res_no_nav["state"] == STATUS_FAILED

        # allow_navigation=True MUST NOT short-circuit on HTTP 200 HTML; falls through to page.goto + page.on("response")
        dest_nav = tmp_path / "nav.pdf"
        res_nav = await capture.try_direct_pdf(page, ctx, "https://pubs.acs.org/doi/pdf/10.1021/x", dest_nav, allow_navigation=True)
        return res_nav, page.goto_calls, dest_nav

    res_nav, goto_calls, dest_nav = asyncio.run(_run())
    assert res_nav["state"] == STATUS_DOWNLOADED
    assert dest_nav.is_file()
    assert len(goto_calls) == 1
    assert ctx.ctx_on_called is False  # Zero context-level response cross-talk


def test_p0_cdp_capture_waits_for_late_candidate_before_deadline(tmp_path):
    pdf_bytes = _make_valid_pdf_bytes(marker="Late CDP PDF")
    b64 = base64.b64encode(pdf_bytes).decode("ascii")
    cdp = _FakeCDPSession(bodies={"req-1": {"body": b64, "base64Encoded": True}})
    ctx = _FakeContext(cdp_session=cdp)

    async def _run():
        page = await ctx.new_page()
        cap = await capture.start_cdp_pdf_capture(ctx, page, "main_pdf")
        assert cap["requests"] == {}

        async def _late_arrival():
            await asyncio.sleep(0.08)
            cdp.emit(
                "Network.responseReceived",
                {
                    "requestId": "req-1",
                    "response": {
                        "url": "https://pubs.acs.org/doi/pdf/10.1021/late",
                        "headers": {"content-type": "application/pdf"},
                    },
                },
            )
            await asyncio.sleep(0.05)
            cdp.emit("Network.loadingFinished", {"requestId": "req-1"})

        task = asyncio.create_task(_late_arrival())
        dest = tmp_path / "cdp_late.pdf"
        res = await capture.save_from_cdp_pdf_capture(cap, dest, "main_pdf", wait_ms=1500)
        await task
        await capture.stop_cdp_pdf_capture(cap, "main_pdf")
        return res, dest, cdp.detached

    res, dest, detached = asyncio.run(_run())
    assert res["state"] == STATUS_DOWNLOADED
    assert dest.is_file()
    assert detached is True


def test_p0_barrier_full_dom_snapshot_and_config_driven_sso():
    import re

    assert barriers.HTML_SNAPSHOT_MAX_CHARS >= 120_000
    assert barriers.BODY_TEXT_SNAPSHOT_MAX_CHARS >= 16_000

    # Verify barriers.py source has zero hardcoded institutional SSO domains
    barrier_src = Path(barriers.__file__).read_text(encoding="utf-8")
    assert re.search(r"\b[a-z0-9-]+\.edu(?:\.[a-z]{2})?\b", barrier_src, re.IGNORECASE) is None
    assert InstitutionConfig().auth_hosts == []
    assert InstitutionConfig().auth_page_titles == []

    # Link located at offset 25,000 (> 6 KB legacy limit) must be preserved in outerHTML
    padding = "<div>" + ("x" * 25_000) + "</div>"
    acs_html = f"<html><body>{padding}<a href='/doi/article-pdf/10.1021/test'>PDF</a></body></html>"
    page = _FakePage(url="https://pubs.acs.org/doi/abs/10.1021/test", title="ACS", html=acs_html, body_text="Abstract")

    snap = asyncio.run(barriers.page_marker_snapshot(page))
    assert "/doi/article-pdf/" in snap["html"]

    # ACS abstract page WITH /article-pdf/ past 6KB should NOT falsely trigger paywall!
    assert (
        barriers.detect_institutional_paywall(
            "https://pubs.acs.org/doi/article-abstract/10.1021/test",
            body_text="Get Access",
            html=snap["html"],
            stage="main_pdf",
        )
        is None
    )
    # Without /article-pdf/ it triggers generic institutional_login_required
    hit_acs = barriers.detect_institutional_paywall(
        "https://pubs.acs.org/doi/article-abstract/10.1021/test",
        body_text="Get Access",
        html="<html><body>No pdf link</body></html>",
        stage="main_pdf",
    )
    assert hit_acs is not None and hit_acs["reason"] == "institutional_login_required"

    # Generic config-driven SSO detection
    cfg = Config(
        institution=InstitutionConfig(
            auth_hosts=["sso.example-uni.edu"],
            auth_url_fragments=["/idp/shibboleth"],
            auth_page_titles=["Example University Sign-On"],
        )
    )
    assert barriers.detect_institutional_auth_redirect("https://sso.example-uni.edu/auth", cfg=cfg)["reason"] == "institution_auth_redirect"
    assert barriers.detect_institutional_auth_redirect("https://other.org/idp/shibboleth/login", cfg=cfg)["reason"] == "institution_auth_redirect"
    assert barriers.detect_institutional_auth_redirect("https://other.org/login", title="Example University Sign-On", cfg=cfg)["reason"] == "institution_auth_redirect"
    assert barriers.detect_institutional_auth_redirect("https://sso.example-uni.edu/auth", cfg=Config()) is None


def test_p0_no_ctx_on_response_anywhere_in_capture_or_generic():
    import ast

    for mod in (capture, generic):
        tree = ast.parse(inspect.getsource(mod))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if (
                    node.func.attr == "on"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "ctx"
                ):
                    raise AssertionError(f"Found forbidden ctx.on(...) call in {mod.__name__}")


def test_p1_elsevier_popup_poll_si_whitelist_and_pdf_before_mp4():
    assert elsevier.ELSEVIER_POPUP_POLL_MS >= 15_000
    assert elsevier.ELSEVIER_SI_CANDIDATE_EXTENSIONS.index("pdf") < elsevier.ELSEVIER_SI_CANDIDATE_EXTENSIONS.index("mp4")

    assert elsevier.is_valid_elsevier_si_download_all_button("Download all images") is False
    assert elsevier.is_valid_elsevier_si_download_all_button("Download all figures") is False
    assert elsevier.is_valid_elsevier_si_download_all_button("Download all tables (PPT)") is False
    assert elsevier.is_valid_elsevier_si_download_all_button("Download all supplementary files") is True
    assert elsevier.is_valid_elsevier_si_download_all_button("Download all supporting files") is True

    idx = elsevier.select_elsevier_si_download_all_button_index(
        ["Download all images", "Download all tables", "Download all supplementary files"]
    )
    assert idx == 2

    # DOM-first SI discovery returns DOM mmc link without probing PII
    html_with_mmc = '<a href="https://ars.els-cdn.com/content/image/1-s2.0-S0378775318300011-mmc1.pdf">Supplementary</a>'
    page = _FakePage(url="https://www.sciencedirect.com/science/article/pii/S0378775318300011", html=html_with_mmc)
    links = asyncio.run(elsevier.get_elsevier_si_links(page, doi="10.1016/j.jpowsour.2018.01.068"))
    assert links == ["https://ars.els-cdn.com/content/image/1-s2.0-S0378775318300011-mmc1.pdf"]


def test_p1_capture_si_rejects_corrupt_and_duplicate_main_pdf_and_preserves_promo_filters(tmp_path):
    main_pdf = tmp_path / "main" / "01_Test.pdf"
    main_pdf.parent.mkdir(parents=True, exist_ok=True)
    main_bytes = _make_valid_pdf_bytes(marker="Main Paper Body")
    main_pdf.write_bytes(main_bytes)

    # Identical bytes as SI -> duplicate_of_main_pdf
    dup_si = tmp_path / "si" / "01_Test_SI.pdf"
    dup_si.parent.mkdir(parents=True, exist_ok=True)
    dup_si.write_bytes(main_bytes)
    ok_dup, reason_dup = capture.looks_like_valid_pdf(dup_si, stage="si", main_pdf_path=main_pdf)
    assert ok_dup is False and reason_dup == "duplicate_of_main_pdf"

    # Corrupt PDF in SI stage -> corrupt_pdf_document
    corrupt_si = tmp_path / "si" / "01_Corrupt_SI.pdf"
    corrupt_si.write_bytes(b"%PDF-1.4\n" + (b"corrupted binary garbage " * 400) + b"\n%%EOF")
    ok_corrupt, reason_corrupt = capture.looks_like_valid_pdf(corrupt_si, stage="si", main_pdf_path=main_pdf)
    assert ok_corrupt is False and reason_corrupt == "corrupt_pdf_document"

    # Promo / ad rejection preserved
    assert urls.is_blocked_pdf_response_url("https://onlinelibrary.wiley.com/wileychem/ad.pdf", "main_pdf") is True
    assert urls.is_blocked_pdf_response_url("https://pubs.acs.org/ppreviews-acs/sample.pdf", "main_pdf") is True
    assert urls.is_blocked_pdf_response_url("https://example.org/preview.pdf", "main_pdf") is True
    assert urls.is_blocked_pdf_response_url("https://www.linkedin.com/share.pdf", "main_pdf") is True


def test_p1_auto_manual_retry_manager_honors_3_transient_attempts(tmp_path, monkeypatch):
    ctx_run = RunContext(project_dir=tmp_path)
    mgr = auto_retry.AutoManualRetryManager(ctx_run, transient_attempts=3, retry_wait_ms=0, transient_rewait_ms=0)
    assert mgr.max_attempts_for_item({"reason": "elsevier_crasolve_shell"}) == 3
    assert mgr.max_attempts_for_item({"reason": "institutional_login_required"}) == 1

    calls = 0

    async def _fake_retry_once(page, ctx, dest, stage, reason, ref, *, main_pdf_path=None):
        nonlocal calls
        calls += 1
        if calls < 3:
            return capture.make_attempt(STATUS_MANUAL, "elsevier_crasolve_shell")
        return capture.make_attempt(STATUS_DOWNLOADED, "recovered", 42, path=str(dest))

    monkeypatch.setattr(mgr, "retry_page_once", _fake_retry_once)

    page = _FakePage(url="https://www.sciencedirect.com/science/article/pii/S1")
    item = {
        "page": page,
        "dest": tmp_path / "01_Els.pdf",
        "stage": "main_pdf",
        "reason": "elsevier_crasolve_shell",
        "ref": {"id": 1, "publisher": "elsevier"},
    }
    res = asyncio.run(mgr.run_item(_FakeContext(), item))
    assert calls == 3
    assert res["state"] == STATUS_DOWNLOADED


# ── Core Engine Feature Tests ────────────────────────────────────────────────

def test_aps_expanded_slugs_cell_ieee_and_universal_meta_discovery():
    # Expanded APS slugs & /supplemental/ SI
    assert urls.aps_pdf_url_from_doi("10.1103/PhysRevResearch.5.013001") == "https://journals.aps.org/prresearch/pdf/10.1103/PhysRevResearch.5.013001"
    assert urls.aps_pdf_url_from_doi("10.1103/PRXEnergy.2.013001") == "https://journals.aps.org/prxenergy/pdf/10.1103/PRXEnergy.2.013001"
    assert urls.aps_pdf_url_from_doi("10.1103/PRXQuantum.4.010301") == "https://journals.aps.org/prxquantum/pdf/10.1103/PRXQuantum.4.010301"
    assert urls.aps_si_urls_from_doi("10.1103/PhysRevApplied.18.014001") == ["https://journals.aps.org/prapplied/supplemental/10.1103/PhysRevApplied.18.014001"]

    # Cell Press /action/showPdf
    assert urls.cell_showpdf_url_from_pii("S259023852000123X") == "https://www.cell.com/action/showPdf?pii=S259023852000123X"

    # IEEE stamp.jsp -> stampPDF/getPDF.jsp iframe extraction
    stamp_html = '<html><body><iframe src="/stampPDF/getPDF.jsp?tp=&arnumber=9876543&ref="></iframe></body></html>'
    assert (
        ieee.extract_ieee_iframe_pdf_url_from_html(stamp_html, "https://ieeexplore.ieee.org/stamp/stamp.jsp?arnumber=9876543")
        == "https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber=9876543&ref="
    )

    # Universal meta / link / JSON-LD PDF discovery
    article_html = """
    <html><head>
      <meta name="citation_pdf_url" content="/content/paper.pdf">
      <link rel="alternate" type="application/pdf" href="https://pub.example.org/alt.pdf">
      <script type="application/ld+json">
        {"associatedMedia": {"encodingFormat": "application/pdf", "contentUrl": "/media/ld.pdf"}}
      </script>
    </head></html>
    """
    discovered = generic.extract_meta_pdf_urls_from_html(article_html, base_url="https://pub.example.org/art/1")
    assert discovered == [
        "https://pub.example.org/content/paper.pdf",
        "https://pub.example.org/alt.pdf",
        "https://pub.example.org/media/ld.pdf",
    ]


def test_capture_multi_si_files_and_sha256_dedup(tmp_path, monkeypatch):
    main_pdf = tmp_path / "main" / "01_Multi.pdf"
    main_pdf.parent.mkdir(parents=True, exist_ok=True)
    main_bytes = _make_valid_pdf_bytes(marker="Main Article")
    main_pdf.write_bytes(main_bytes)

    si1_bytes = _make_valid_pdf_bytes(marker="SI Document One")
    si_xlsx_bytes = b"PK\x03\x04xlsx_binary_content" * 300

    async def _fake_direct_pdf(page, ctx, url, dest, **kw):
        if "dup_main" in url:
            ok, reason = capture.save_pdf_bytes_atomically(main_bytes, dest, "si", main_pdf_path=main_pdf)
            return capture.make_attempt(STATUS_DOWNLOADED if ok else STATUS_FAILED, reason, path=str(dest))
        if "si1" in url or "si1_mirror" in url:
            ok, reason = capture.save_pdf_bytes_atomically(si1_bytes, dest, "si", main_pdf_path=main_pdf)
            return capture.make_attempt(STATUS_DOWNLOADED, "ok", len(si1_bytes) // 1024, path=str(dest))
        return capture.make_attempt(STATUS_FAILED, "miss")

    async def _fake_direct_asset(page, ctx, url, dest_base, **kw):
        dest = dest_base.with_suffix(".xlsx")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(si_xlsx_bytes)
        return {"state": STATUS_DOWNLOADED, "reason": "non_pdf_asset_saved", "size_kb": 5, "asset_ext": ".xlsx", "asset_path": str(dest), "path": str(dest)}

    monkeypatch.setattr(generic, "try_direct_pdf", _fake_direct_pdf)
    monkeypatch.setattr(generic, "try_direct_asset", _fake_direct_asset)

    si_base = tmp_path / "si" / "01_Multi_SI"
    si_links = [
        "https://pub.example.org/dup_main.pdf",     # matches main PDF -> rejected
        "https://pub.example.org/si1.pdf",          # saved as _SI.pdf
        "https://pub.example.org/si1_mirror.pdf",   # identical SHA256 to si1 -> rejected
        "https://pub.example.org/si2_data.xlsx",    # saved as _SI_2.xlsx
    ]
    res = asyncio.run(
        generic.capture_multi_si_files(
            _FakePage(url="https://pub.example.org/article"),
            _FakeContext(),
            {"id": 1, "publisher": "acs"},
            si_base,
            si_links,
            main_pdf_path=main_pdf,
        )
    )
    assert res["state"] == STATUS_DOWNLOADED
    assert len(res["files"]) == 2
    assert Path(res["files"][0]).name == "01_Multi_SI.pdf"
    assert Path(res["files"][1]).name == "01_Multi_SI_2.xlsx"


def test_session_launch_args_and_dual_backend_routing():
    cfg = Config()
    cfg.browser.disable_extensions = True
    args = session.build_edge_launch_args(cfg)
    assert "--disable-extensions" in args
    bypass_arg = next(a for a in args if a.startswith("--proxy-bypass-list="))
    assert "sciencedirect.com;*.sciencedirect.com" in bypass_arg
    assert "pubs.acs.org;*.pubs.acs.org" in bypass_arg

    assert session.select_initial_backend("ccs", "auto", cloak_available=True) == "cloak"
    assert session.select_initial_backend("acs", "auto", cloak_available=True) == "edge"
    assert session.select_initial_backend("ccs", "auto", cloak_available=False) == "edge"

    assert session.should_switch_backend("edge", "cloudflare_challenge_page", cloak_available=True) == "cloak"
    assert session.should_switch_backend("edge", "cloudflare_challenge_page", cloak_available=False) is None
    assert session.should_switch_backend("cloak", "institutional_login_required", cloak_available=True) == "edge"


def test_gui_interaction_channel_emits_and_resolves_future(tmp_path):
    bus = EventBus(tmp_path / "events.jsonl")
    ch = manual.GUIInteractionChannel(event_bus=bus)

    async def _run():
        task = asyncio.create_task(
            ch.prompt_manual_queue(
                [{"id": 1, "label": "Lee2024", "doi": "10.1021/x", "publisher": "acs", "stage": "main_pdf", "reason": "captcha", "url": "https://pubs.acs.org"}],
                trigger="test",
            )
        )
        await asyncio.sleep(0.05)
        pending = ch.pending_requests()
        assert len(pending) == 1
        assert ch.resolve(pending[0], "retry") is True
        return await task

    import json

    ans = asyncio.run(_run())
    bus.flush()
    bus.close()
    assert ans == "retry"
    events = [
        json.loads(line)
        for line in (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(events) == 2
    assert events[0]["stage"] == "hitl" and events[0]["action"] == "hitl_required"
    assert events[1]["stage"] == "hitl" and events[1]["result"] == "retry"
    assert events[1]["request_id"] == events[0]["request_id"]


def test_run_controller_round_robin_dry_run_and_circuit_breaker_flush(tmp_path, monkeypatch):
    # 1. Round-robin interleaving
    refs = [
        {"id": 1, "publisher": "acs", "doi": "10.1021/1"},
        {"id": 2, "publisher": "acs", "doi": "10.1021/2"},
        {"id": 3, "publisher": "wiley", "doi": "10.1002/3"},
        {"id": 4, "publisher": "elsevier", "doi": "10.1016/4"},
    ]
    rr = list(runner_mod.build_round_robin_deque(refs))
    assert [r["id"] for r in rr] == [1, 3, 4, 2]

    # 2. Dry-run executes cleanly without Playwright and marks run_state.sqlite
    proj_dry = tmp_path / "proj_dry"
    ctrl_dry = runner_mod.RunController(
        proj_dry,
        refs,
        run_config=RunConfig(dry_run=True, year_range=None, publishers={"acs", "wiley"}),
    )
    dry_res = asyncio.run(ctrl_dry.run())
    assert dry_res["dry_run"] is True
    assert dry_res["total_refs"] == 3
    assert dry_res["publishers"] == ["acs", "wiley"]

    # 3. Full RunController run with mocked Playwright verifying circuit breaker + deterministic CSV/postmortem flush
    proj_live = tmp_path / "proj_live"
    refs_cb = [
        {"id": 3, "label": "W3", "publisher": "wiley", "doi": "10.1002/w3", "status": "verified"},
        {"id": 1, "label": "A1", "publisher": "acs", "doi": "10.1021/a1", "status": "verified"},
        {"id": 2, "label": "A2", "publisher": "acs", "doi": "10.1021/a2", "status": "verified"},
        {"id": 4, "label": "A4", "publisher": "acs", "doi": "10.1021/a4", "status": "verified"},
    ]

    class _MockAsyncPW:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *args):
            return False

    import playwright.async_api as pw_api

    monkeypatch.setattr(pw_api, "async_playwright", lambda: _MockAsyncPW())

    fake_ctx = _FakeContext()

    async def _fake_get_ctx(self, backend="edge"):
        return fake_ctx

    monkeypatch.setattr(runner_mod.BrowserSessionManager, "get_context", _fake_get_ctx)
    monkeypatch.setattr(runner_mod.BrowserSessionManager, "close_all", lambda self: asyncio.sleep(0))

    ctrl = runner_mod.RunController(
        proj_live,
        refs_cb,
        run_config=RunConfig(auto_mode=True, download_si=False),
        jitter_range=(0.0, 0.0),
        sso_probe_enabled=False,
    )
    # Disable OA fast-lane for this test so refs exercise browser circuit breaker
    ctrl.cfg.oa.enabled = False

    async def _fake_download_one(ctx, ref, *, backend="edge"):
        if ref["publisher"] == "acs":
            return {
                "id": ref["id"],
                "label": ref["label"],
                "doi": ref["doi"],
                "publisher": "acs",
                "pdf_status": "manual_pending (institutional_login_required)",
                "si_status": "skipped",
                "main_path": "",
                "si_paths": "[]",
                "_barrier_reason": "institutional_login_required",
            }
        return {
            "id": ref["id"],
            "label": ref["label"],
            "doi": ref["doi"],
            "publisher": "wiley",
            "pdf_status": "downloaded (10 KB)",
            "si_status": "skipped (main_only)",
            "main_path": "main/03_W3.pdf",
            "si_paths": "[]",
        }

    # Pre-short-circuit cooldown after 2nd ACS failure using stop_requested when all remaining are in cooldown
    orig_breaker = ctrl.run_ctx.get_breaker("acs")
    orig_breaker.cooldown_seconds = 0.05  # Fast cooldown so test finishes immediately while proving deferral

    monkeypatch.setattr(ctrl, "download_one", _fake_download_one)
    res = asyncio.run(ctrl.run())

    assert len(res["rows"]) == 4
    csv_path = proj_live / "download_report.csv"
    assert csv_path.is_file()
    with open(csv_path, "r", encoding="utf-8", newline="") as f:
        csv_rows = list(csv.DictReader(f))
    # Deterministic ref_id sort despite round-robin execution order
    assert [int(r["id"]) for r in csv_rows] == [1, 2, 3, 4]
    assert orig_breaker.tripped_count >= 1
    assert (ctrl.run_dir / "postmortem.md").is_file()


def test_live_observation_plos_si_chemrxiv_url_si_manual_barrier_and_httpx_fallback(tmp_path, monkeypatch):
    # 3. PLOS ONE type=supplementary recognized without /article/ -40 penalty, and chemrxiv article_url
    plos_si = "https://journals.plos.org/plosone/article/file?type=supplementary&id=10.1371/journal.pone.0123456.s001"
    assert generic.is_probable_si_anchor(plos_si, "Supporting Information", "plos") is True
    assert generic.si_link_score(plos_si, "plos", "Supporting Information") >= 150
    assert urls.article_url("10.26434/chemrxiv.15000484/v1", "chemrxiv") == (
        "https://doi.org/10.26434/chemrxiv.15000484/v1"
    )

    # 4a. _download_si_for_ref catches ManualInterventionRequired cleanly instead of crashing RunController
    ctrl = runner_mod.RunController(tmp_path / "si_barrier_proj", [{"id": 1, "doi": "10.1021/x", "publisher": "acs"}])

    async def _raise_barrier(*args, **kwargs):
        raise barriers.ManualInterventionRequired("cloudflare_challenge_page", "https://pubs.acs.org/doi/10.1021/x")

    monkeypatch.setattr(runner_mod, "ensure_landing_page_for_si", _raise_barrier)
    try:
        si_res = asyncio.run(
            ctrl._download_si_for_ref(
                _FakePage(url="https://pubs.acs.org/doi/10.1021/x"),
                _FakeContext(),
                {"id": 1, "doi": "10.1021/x", "publisher": "acs"},
                tmp_path / "si_barrier_proj" / "si" / "01_SI",
                main_pdf_path=None,
                backend="edge",
            )
        )
    finally:
        ctrl.event_bus.close()
        ctrl.store.close()
    assert si_res["state"] == STATUS_MANUAL
    assert si_res["reason"] == "cloudflare_challenge_page"

    # 4b. >= 60s timeout for SI / Beilstein & bypassed httpx fallback on ctx.request.get exception
    assert capture.direct_pdf_request_timeout_ms("https://www.beilstein-journals.org/bjnano/content/pdf/x.pdf", "main_pdf", 10_000) >= 60_000
    assert capture.direct_pdf_request_timeout_ms("https://pubs.acs.org/doi/suppl/10.1021/x/suppl.pdf", "si", 10_000) >= 60_000
    assert capture.pdf_js_fetch_timeout_ms("https://www.beilstein-journals.org/bjnano/content/pdf/x.pdf", "main_pdf") >= 60_000

    pdf_bytes = _make_valid_pdf_bytes(marker="Beilstein SI Fallback")

    async def _failing_ctx_get(url: str, **kw: Any) -> _FakeRequestResp:
        raise TimeoutError("pipe timeout")

    async def _fake_httpx_fallback(url: str, dest: Path, ext: str, timeout_ms: int = 0, **kw: Any) -> dict[str, Any]:
        assert timeout_ms >= 60_000
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(pdf_bytes)
        return capture.make_attempt(STATUS_DOWNLOADED, "httpx_ok", len(pdf_bytes) // 1024, path=str(dest))

    monkeypatch.setattr(capture, "download_asset_via_httpx", _fake_httpx_fallback)
    dest_si = tmp_path / "si" / "01_Fallback_SI.pdf"
    res = asyncio.run(
        capture.try_direct_pdf(
            _FakePage(url="https://www.beilstein-journals.org/bjnano/articles/1"),
            _FakeContext(request_get_fn=_failing_ctx_get),
            "https://www.beilstein-journals.org/bjnano/content/pdf/x.pdf",
            dest_si,
            stage="si",
            allow_navigation=False,
        )
    )
    assert res["state"] == STATUS_DOWNLOADED
    assert dest_si.is_file()



@pytest.mark.parametrize(
    ("with_si", "main_only"),
    [(False, False), (True, False), (True, True)],
)
def test_zotero_skip_uses_only_identified_si(tmp_path, monkeypatch, with_si, main_only):
    from ref_downloader.zotero import dedup

    ref = {"id": 1, "doi": "10.1021/test", "label": "Example", "publisher": "acs"}
    db = tmp_path / "zotero.sqlite"
    db.touch()
    si = tmp_path / "article_SI.pdf"
    attachments = [tmp_path / "article.pdf", tmp_path / "accepted-manuscript.pdf"]
    if with_si:
        attachments.append(si)
    for path in attachments:
        path.write_bytes(b"%PDF-1.7")
    monkeypatch.setattr(dedup, "index_zotero_pdfs", lambda *a, **kw: {ref["doi"]: attachments})
    monkeypatch.setattr(dedup, "resolve_zotero_base_dir", lambda *a: None)

    cfg = Config()
    cfg.zotero.db_path = str(db)
    cfg.oa.enabled = False
    project_dir = tmp_path / "project"
    config = RunConfig(zotero_dedup="skip", oa_only=True, main_only=main_only)
    ctrl = runner_mod.RunController(project_dir, [ref], cfg=cfg, run_config=config)
    row = asyncio.run(ctrl.run())["rows"][0]

    if with_si and not main_only:
        assert row["si_status"].startswith("already_exists")
        assert json.loads(row["si_paths"]) == [str(si)]
    else:
        assert row["si_status"] == ("skipped_zotero" if main_only else "not_attempted")
        assert json.loads(row["si_paths"]) == []


def test_run_waits_for_si_retry_scheduled_after_main_retry(tmp_path, monkeypatch):
    from playwright import async_api

    @asynccontextmanager
    async def fake_playwright():
        yield object()

    fake_ctx = _FakeContext()
    stages = []

    async def get_context(self, backend):
        return fake_ctx

    async def close_all(self):
        assert stages == ["main_pdf", "si"]

    async def dispatch_main(*args, **kwargs):
        return capture.make_attempt(STATUS_MANUAL, "transient_challenge")

    async def download_si(*args, **kwargs):
        return capture.make_attempt(STATUS_MANUAL, "transient_challenge")

    async def retry_page_once(page, ctx, dest, stage, reason, ref, **kwargs):
        stages.append(stage)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"%PDF-1.7")
        return capture.make_attempt(STATUS_DOWNLOADED, "ok", 1, path=str(dest))

    monkeypatch.setattr(async_api, "async_playwright", fake_playwright)
    monkeypatch.setattr(runner_mod.BrowserSessionManager, "get_context", get_context)
    monkeypatch.setattr(runner_mod.BrowserSessionManager, "close_all", close_all)
    cfg = Config()
    cfg.oa.enabled = False
    refs = [{"id": 1, "doi": "10.1021/test", "label": "Example", "publisher": "acs"}]
    ctrl = runner_mod.RunController(
        tmp_path, refs, cfg=cfg, run_config=RunConfig(auto_mode=True, browser_backend="edge"),
        sso_probe_enabled=False,
    )
    ctrl.auto_manual_mgr.retry_wait_ms = 0
    monkeypatch.setattr(ctrl, "_dispatch_main_pdf", dispatch_main)
    monkeypatch.setattr(ctrl, "_download_si_for_ref", download_si)
    monkeypatch.setattr(ctrl.auto_manual_mgr, "retry_page_once", retry_page_once)

    row = asyncio.run(ctrl.run())["rows"][0]
    assert row["si_status"].startswith("downloaded")
    assert json.loads(row["si_paths"]) == ["si/01_Example_SI.pdf"]
