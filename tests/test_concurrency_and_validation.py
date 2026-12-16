"""Offline concurrency, crash-safety, proxy-bypass, and GUI API validation tests."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from ref_downloader.browser.capture import download_asset_via_httpx
from ref_downloader.browser.session import build_edge_launch_args
from ref_downloader.config import Config, NetworkConfig, save_local_config
from ref_downloader.events import EventBus, load_events_by_ref
from ref_downloader.gui.app import create_app
from ref_downloader.models import canonicalize_doi_input, looks_like_doi, normalize_doi
from ref_downloader.network import (
    build_chromium_proxy_bypass_list,
    build_no_proxy_env,
    make_httpx_client,
    resolve_api_proxy,
    should_bypass_proxy,
)
from ref_downloader.pipeline.inputs import parse_identifier_token
from ref_downloader.pipeline.runner import RunController
from ref_downloader.publishers.registry import detect_publisher
from ref_downloader.publishers.urls import rsc_article_parts_from_doi
from ref_downloader.state import RunStore
from ref_downloader.zotero.rdf_export import export_zotero_rdf


# ── 1. Crash & Concurrency Probes (RunStore + EventBus + .part) ───────────────

def test_eventbus_concurrent_burst_and_sse_attach_detach(tmp_path: Path) -> None:
    async def _run() -> None:
        events_path = tmp_path / "events.jsonl"
        eb = EventBus(events_path)
        loop = asyncio.get_running_loop()

        q1 = eb.subscribe(loop, maxsize=2000)
        q2 = eb.subscribe(loop, maxsize=25)

        def worker(tid: int) -> None:
            for i in range(100):
                eb.emit("probe", "burst", "ok", detail=f"t={tid},i={i}", ref={"id": (tid * 100 + i) % 10 + 1})

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(4)]
        for t in threads:
            t.start()
        await asyncio.sleep(0.01)
        eb.unsubscribe(q2)
        for t in threads:
            t.join()

        await asyncio.sleep(0.05)
        eb.flush(timeout=2.0)
        eb.close(timeout=2.0)
        eb.emit("probe", "after_close", "ok")

        lines = events_path.read_text(encoding="utf-8").strip().splitlines()
        grouped = load_events_by_ref(events_path)
        assert len(lines) == 400
        assert sum(len(v) for v in grouped.values()) == 400
        assert q1.qsize() == 400

    asyncio.run(_run())


def test_runstore_concurrent_write_report_csv_is_thread_safe(tmp_path: Path) -> None:
    store = RunStore(tmp_path)
    errors: list[str] = []
    barrier = threading.Barrier(8)

    def worker(tid: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            for i in range(25):
                rid = tid * 25 + i + 1
                store.upsert_ref_result(
                    {
                        "id": rid,
                        "label": f"Author{rid}_JACS",
                        "doi": f"10.1021/jacs.{rid}",
                        "publisher": "acs",
                        "pdf_status": "downloaded (100 KB)",
                    }
                )
                store.write_report_csv()
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    rows = store.as_report_rows()
    store.close()
    assert errors == []
    assert [int(r["id"]) for r in rows] == list(range(1, 201))


def test_sync_report_si_discovery_with_brackets_in_label(tmp_path: Path) -> None:
    (tmp_path / "main").mkdir(parents=True, exist_ok=True)
    (tmp_path / "si").mkdir(parents=True, exist_ok=True)
    (tmp_path / "main" / "003_Gamma[1]2022_Science.pdf").write_bytes(b"%PDF-1.4\n" + b"M" * 6000 + b"\n%%EOF")
    (tmp_path / "si" / "003_Gamma[1]2022_Science_SI.pdf").write_bytes(b"%PDF-1.4\n" + b"S" * 6000 + b"\n%%EOF")

    store = RunStore(tmp_path)
    store.upsert_ref_result(
        {"id": 3, "label": "Gamma[1]2022_Science", "doi": "10.1126/science.abc1234", "publisher": "science"}
    )
    synced = store.sync_report_with_existing_files(layout="split-si", max_id=100)
    store.close()
    assert "003_Gamma[1]2022_Science_SI.pdf" in synced[0]["si_paths"]


def test_sync_report_clears_stale_main_path_when_deleted(tmp_path: Path) -> None:
    (tmp_path / "main").mkdir(parents=True, exist_ok=True)
    pdf_path = tmp_path / "main" / "01_Alpha2020_NatEnergy.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n" + b"A" * 6000 + b"\n%%EOF")

    store = RunStore(tmp_path)
    store.upsert_ref_result(
        {
            "id": 1,
            "label": "Alpha2020_NatEnergy",
            "doi": "10.1038/s41560-020-0001-1",
            "publisher": "nature",
            "main_path": "main/01_Alpha2020_NatEnergy.pdf",
            "pdf_status": "downloaded (5 KB)",
        }
    )
    pdf_path.unlink()
    synced = store.sync_report_with_existing_files(layout="split-si", max_id=10)
    store.close()
    assert synced[0]["main_path"] == ""


def test_download_asset_via_httpx_cleans_eff_part_on_stream_abort(tmp_path: Path) -> None:
    class BrokenStreamResp:
        status_code = 200
        headers = {"content-type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def aiter_bytes(self, chunk_size: int = 131072):
            yield b"partial_xlsx_bytes"
            raise ConnectionResetError("stream aborted")

    class BrokenClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def stream(self, *args, **kwargs):
            return BrokenStreamResp()

    dest_asset = tmp_path / "01_Test_SI.bin"
    with patch("ref_downloader.browser.capture.make_async_httpx_client", return_value=BrokenClient()):
        res = asyncio.run(download_asset_via_httpx("https://example.org/si?id=1", dest_asset, ".bin", stage="si"))

    assert res["state"] == "failed_auto"
    assert list(tmp_path.glob("*.part")) == []


# ── 2. Boundary & Adversarial Input Probes ────────────────────────────────────

@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("10．1021／jacs．0c00001", "10.1021/jacs.0c00001"),
        ("{doi:10.1021/jacs.0c00001}", "10.1021/jacs.0c00001"),
        ("{doi: 10．1021／jacs．0c00001}.", "10.1021/jacs.0c00001"),
        ("(https://doi.org/10.1021/jacs.0c00001).", "10.1021/jacs.0c00001"),
        ('"https://dx.doi.org/10.1021/jacs.0c00001",', "10.1021/jacs.0c00001"),
        ("10.1021%2Fjacs.0c00001", "10.1021/jacs.0c00001"),
    ],
)
def test_step0_weird_doi_canonicalization_with_outer_punctuation_and_encoding(
    raw: str, expected: str
) -> None:
    assert normalize_doi(raw) == expected
    assert looks_like_doi(raw) is True
    assert parse_identifier_token(raw).doi == expected


def test_rsc_decade_and_adversarial_journals() -> None:
    assert rsc_article_parts_from_doi("10.1039/c0cc00001a") == (2010, "cc", "c0cc00001a")
    assert rsc_article_parts_from_doi("10.1039/c6ta00001a") == (2016, "ta", "c6ta00001a")
    assert rsc_article_parts_from_doi("10.1039/b912345a") == (2009, "", "b912345a")
    assert detect_publisher("10.26434/chemrxiv-2024-abc", "ChemRxiv", member_id="316") == "chemrxiv"
    assert detect_publisher("10.9999/unknown1", "Science China Chemistry") == "unknown"
    assert detect_publisher("10.9999/unknown2", "National Science Review") == "unknown"
    assert detect_publisher("10.9999/unknown3", "Condensed Matter") == "unknown"
    assert detect_publisher("10.9999/unknown4", "Electrochemistry") == "unknown"
    assert detect_publisher("10.9999/unknown5", "Journal of Materials Chemistry A") == "unknown"


def test_rdf_export_strips_xml_illegal_control_chars(tmp_path: Path) -> None:
    refs = [
        {
            "id": 1,
            "doi": "10.1021/jacs.4c00001",
            "label": "Smith2024_JACS",
            "title": "H2 & CO2 <Catalysis>\x0b\x0c",
            "authors_list": [{"family": "O'Connor & Smith", "given": "A<B>"}],
            "year": 2024,
            "journal": "J. Am. Chem. Soc.",
        }
    ]
    rdf_path = export_zotero_rdf(refs, [], tmp_path)
    ET.fromstring(rdf_path.read_text(encoding="utf-8"))


# ── 3. Clash Proxy Bypass Edge Probes ─────────────────────────────────────────

def test_clash_proxy_bypass_edge_cases() -> None:
    cfg = Config()
    cfg.network.extra_bypass_domains = ["Sub.Custom.ORG:8443"]

    assert should_bypass_proxy("HTTPS://PUBS.ACS.ORG:443/doi/pdf/10.1021/test", cfg) is True
    assert should_bypass_proxy("https://acs.org/", cfg) is True
    assert should_bypass_proxy("https://custom.org/test", cfg) is False
    assert should_bypass_proxy("https://a.sub.custom.org/test", cfg) is True
    assert should_bypass_proxy("https://evilacs.org/pdf", cfg) is False
    assert should_bypass_proxy("https://api.crossref.org/works", cfg) is False

    cfg_socks = Config(network=NetworkConfig(api_proxy="socks5://127.0.0.1:7897"))
    _, warn = resolve_api_proxy(cfg_socks)
    assert warn is not None
    client = make_httpx_client("https://api.crossref.org/works", cfg_socks)
    client.close()

    no_proxy = build_no_proxy_env(cfg, existing="internal.corp, *.local")
    assert "internal.corp" in no_proxy and "*.local" in no_proxy and "pubs.acs.org" in no_proxy

    bypass_list = build_chromium_proxy_bypass_list(cfg)
    tokens = bypass_list.split(";")
    assert "acs.org" in tokens and "*.acs.org" in tokens
    assert any(a.startswith("--proxy-bypass-list=") for a in build_edge_launch_args(cfg))


# ── 4. GUI FastAPI Concurrency & Security Edge Probes ─────────────────────────

def test_gui_restricts_browser_requests_to_its_own_origin(tmp_path):
    app = create_app(config_path=tmp_path / "config.toml")
    with TestClient(app, base_url="http://127.0.0.1:8123") as client:
        same = {"Origin": "http://127.0.0.1:8123"}
        assert client.post("/api/pause", headers=same).status_code == 200
        assert client.get("/api/health").status_code == 200
        for origin in ("http://127.0.0.1:8124", "https://example.org", "null"):
            assert client.post("/api/pause", headers={"Origin": origin}).status_code == 403


def test_gui_preview_keeps_previous_batch_on_input_conflict(tmp_path, monkeypatch):
    project = tmp_path / "batch"
    project.mkdir()
    cached = project / "refs_raw.json"
    original = json.dumps({"references": [{"id": 1, "doi": "10.1000/first"}]})
    cached.write_text(original, encoding="utf-8")
    incoming = {"references": [{"id": 1, "doi": "10.1000/second"}]}
    monkeypatch.setattr("ref_downloader.gui.app.resolve_batch_inputs", lambda *a, **kw: {
        "mode": "b", "project_name": "batch", "refs_raw": incoming,
    })
    app = create_app(config_path=tmp_path / "config.toml")
    with TestClient(app) as client, patch("ref_downloader.gui.app.validate_references") as validate:
        res = client.post("/api/preview", json={"input": "batch.bib", "output_dir": str(tmp_path)})
        assert res.status_code == 400
        validate.assert_not_called()
        assert cached.read_text(encoding="utf-8") == original


def test_cli_and_gui_retry_pending_si_after_main_success(tmp_path):
    from ref_downloader import cli
    from unittest.mock import AsyncMock

    refs = [{"id": 1}, {"id": 2}]
    (tmp_path / "refs_validated.json").write_text(json.dumps({"references": refs}), encoding="utf-8")
    store = RunStore(tmp_path)
    try:
        for rid, status in [(1, "manual_pending (verification)"), (2, "downloaded")]:
            store.upsert_ref_result({"id": rid, "pdf_status": "downloaded", "si_status": status})
    finally:
        store.close()
    with patch.object(cli, "RunController") as controller:
        controller.return_value.run = AsyncMock(return_value={"rows": []})
        assert cli.main(["retry", str(tmp_path), "--failed-only", "--json"]) == 0
        assert controller.call_args.kwargs["run_config"].only_ids == {1}

    app = create_app(config_path=tmp_path / "config.toml")
    manager = app.state.session_manager
    with TestClient(app) as client, patch.object(manager, "_launch_controller", return_value={}) as launch:
        res = client.post("/api/retry", json={"project_dir": str(tmp_path), "failed_only": True})
        assert res.status_code == 200
        assert launch.call_args.args[2].only_ids == {1}


def test_gui_open_path_blocks_traversal_and_malformed_json(tmp_path: Path) -> None:
    cfg_path = tmp_path / "local.toml"
    save_local_config({"crossref": {"mailto": "probe@example.com"}}, target_path=cfg_path)
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")

    app = create_app(config_path=cfg_path)
    with TestClient(app, raise_server_exceptions=False) as client:
        app.state.session_manager.active_project_dir = proj_dir
        with patch.object(os, "startfile", create=True) as mock_start:
            resp_trav = client.post("/api/open-path", json={"path": "../outside.txt"})
        assert resp_trav.status_code in (400, 403)
        mock_start.assert_not_called()

        for ep in ("/api/open-path", "/api/preview", "/api/run"):
            bad = client.post(ep, content=b"{bad", headers={"Content-Type": "application/json"})
            assert 400 <= bad.status_code < 500


def test_gui_mark_no_si_rejects_invalid_doi(tmp_path: Path) -> None:
    cfg_path = tmp_path / "local.toml"
    save_local_config({"crossref": {"mailto": "probe@example.com"}}, target_path=cfg_path)
    app = create_app(config_path=cfg_path)
    with TestClient(app) as client:
        resp_bad = client.post("/api/mark-no-si/not-a-doi")
        assert resp_bad.status_code == 400


def test_gui_put_config_rejects_invalid_values(tmp_path: Path) -> None:
    cfg_path = tmp_path / "local.toml"
    save_local_config({"crossref": {"mailto": "probe@example.com"}}, target_path=cfg_path)
    app = create_app(config_path=cfg_path)
    with TestClient(app) as client:
        resp = client.put(
            "/api/config",
            json={"browser": {"backend": "invalid_backend"}, "network": {"request_timeout_s": -10}},
        )
        assert resp.status_code in (400, 422)


def test_save_local_config_concurrent_threads_same_pid(tmp_path: Path) -> None:
    cfg_path = tmp_path / "local.toml"
    errors: list[str] = []

    def worker(tid: int) -> None:
        try:
            for i in range(15):
                save_local_config({"user": {"verified_no_si_dois": [f"10.1021/t{tid}.{i}"]}}, target_path=cfg_path)
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []


def test_gui_resume_after_stop_does_not_override_stopped_state(tmp_path: Path) -> None:
    cfg_path = tmp_path / "local.toml"
    save_local_config({"crossref": {"mailto": "probe@example.com"}}, target_path=cfg_path)
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir(parents=True, exist_ok=True)
    (proj_dir / "refs_validated.json").write_text(
        json.dumps(
            {
                "parent_doi": "10.1000/test",
                "references": [
                    {"id": 1, "doi": "10.1021/test1", "status": "verified", "label": "A2024_JACS", "publisher": "acs"}
                ],
            }
        ),
        encoding="utf-8",
    )

    async def slow_run(self):
        while not self.run_ctx.stop_requested:
            await self.paused_event.wait()
            if self.run_ctx.stop_requested:
                break
            await asyncio.sleep(0.02)
        # Simulate cleanup (e.g., closing browser pages) taking 150ms after stop is requested
        await asyncio.sleep(0.15)
        return {"rows": []}

    app = create_app(config_path=cfg_path)
    with patch.object(RunController, "run", slow_run):
        with TestClient(app) as client:
            assert client.post("/api/run", json={"project_dir": str(proj_dir)}).status_code == 200
            client.post("/api/pause")
            client.post("/api/stop")
            res_resume = client.post("/api/resume").json()
            time.sleep(0.2)
            assert res_resume["ok"] is False
            assert client.get("/api/state").json()["run_state"] == "stopped"


def test_gui_hitl_resolved_sse_contract(tmp_path: Path) -> None:
    from ref_downloader.queues.manual import GUIInteractionChannel

    async def _run() -> None:
        eb = EventBus()
        loop = asyncio.get_running_loop()
        q = eb.subscribe(loop, maxsize=50)
        ch = GUIInteractionChannel(eb)

        waiter = asyncio.create_task(ch.prompt_sso_login("acs", "https://pubs.acs.org/"))
        await asyncio.sleep(0.02)

        pending = ch.pending_requests()
        assert len(pending) == 1
        req_id = pending[0]
        assert ch.resolve(req_id, "retry") is True
        decision = await waiter
        assert decision == "continue"

        events = []
        while not q.empty():
            events.append(q.get_nowait())
        eb.unsubscribe(q)
        eb.close()

        actions = [e.get("action") for e in events]
        assert "hitl_required" in actions
        assert "hitl_resolved" in actions
        resolved_evt = next(e for e in events if e.get("action") == "hitl_resolved")
        assert resolved_evt.get("request_id") == req_id
        assert resolved_evt.get("decision") == "retry"

    asyncio.run(_run())


def test_fail_fast_env_propagation_cli_and_gui(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ref_downloader.cli import main as cli_main

    monkeypatch.setenv("REF_DOWNLOADER_FAIL_FAST", "1")
    cfg_path = tmp_path / "local.toml"
    save_local_config({"crossref": {"mailto": "probe@example.com"}}, target_path=cfg_path)
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir(parents=True, exist_ok=True)
    (proj_dir / "refs_validated.json").write_text(
        json.dumps(
            {
                "parent_doi": "10.1000/test",
                "references": [
                    {"id": 1, "doi": "10.1021/test1", "status": "verified", "label": "A2024_JACS", "publisher": "acs"}
                ],
            }
        ),
        encoding="utf-8",
    )

    captured_cli: list[bool] = []

    async def capture_run(self):
        captured_cli.append(bool(self.run_config.fail_fast))
        return {"run_id": "dry", "total_refs": 1, "rows": []}

    with patch.object(RunController, "run", capture_run):
        rc = cli_main(["--config", str(cfg_path), "download", str(proj_dir), "--dry-run"])
        assert rc == 0
    assert captured_cli == [True]

    captured_gui: list[bool] = []

    async def capture_gui_run(self):
        captured_gui.append(bool(self.run_config.fail_fast))
        return {"run_id": "dry", "total_refs": 1, "rows": []}

    app = create_app(config_path=cfg_path)
    with patch.object(RunController, "run", capture_gui_run):
        with TestClient(app) as client:
            r_run = client.post("/api/run", json={"project_dir": str(proj_dir), "dry_run": True})
            assert r_run.status_code == 200
            time.sleep(0.05)
            r_retry = client.post("/api/retry", json={"project_dir": str(proj_dir), "failed_only": False})
            assert r_retry.status_code == 200
            time.sleep(0.05)
    assert captured_gui == [True, True]
