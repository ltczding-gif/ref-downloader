"""Offline tests for unified `refdl` CLI, thin skill wrappers, and FastAPI/pywebview GUI."""

from __future__ import annotations

import asyncio
import json
import re
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ref_downloader import cli
from ref_downloader.gui import desktop
from ref_downloader.gui.app import create_app
from ref_downloader.pipeline import extract as extract_mod
from ref_downloader.pipeline import validate as validate_mod


# ── 1. Unified `refdl` CLI ───────────────────────────────────────────────────

def test_cli_help_exposes_all_9_subcommands(capsys):
    parser = cli.build_parser()
    help_text = parser.format_help()
    for subcmd in ("run", "extract", "validate", "download", "retry", "status", "export", "doctor", "gui"):
        assert subcmd in help_text


def test_cli_optional_input_validation_exit_2_and_pdf_dir_acceptance(tmp_path, capsys):
    # No input, --zotero-collection, or --pdf-dir -> exit code 2
    rc_run = cli.main(["run", "--json"])
    assert rc_run == 2
    err_run = json.loads(capsys.readouterr().out)
    assert err_run["ok"] is False

    rc_ext = cli.main(["extract", "--json"])
    assert rc_ext == 2
    err_ext = json.loads(capsys.readouterr().out)
    assert err_ext["ok"] is False

    # --pdf-dir without positional input succeeds
    pdf_dir = tmp_path / "pdfs"
    pdf_dir.mkdir()
    out_dir = tmp_path / "out"
    rc_ok = cli.main(["extract", "--pdf-dir", str(pdf_dir), "--output-dir", str(out_dir), "--yes", "--json"])
    assert rc_ok == 0
    ext_payload = json.loads(capsys.readouterr().out)
    assert ext_payload["ok"] is True
    assert ext_payload["mode"] == "b"
    assert Path(ext_payload["raw_path"]).is_file()


def test_cli_doctor_offline_json(capsys, tmp_path):
    cfg_file = tmp_path / "cfg.toml"
    cfg_file.write_text('[crossref]\nmailto = "tester@example.org"\n', encoding="utf-8")

    rc = cli.main(["doctor", "--offline", "--config", str(cfg_file), "--json"])
    assert rc == 0
    diag = json.loads(capsys.readouterr().out)
    assert diag["crossref_mailto"] == "tester@example.org"
    assert "python" in diag and diag["python"]["ok"] is True
    assert "playwright" in diag
    assert "edge" in diag
    assert "cloakbrowser" in diag
    assert "gui" in diag and "webview2_runtime" in diag["gui"]
    assert "network" in diag and diag["network"]["bypass_domain_count"] >= 50
    assert "zotero" in diag
    assert diag["apis"] == []


def test_cli_extract_validate_run_dry_status_export_json(tmp_path, capsys, monkeypatch):
    bib = tmp_path / "batch.bib"
    bib.write_text(
        "@article{Lee2024,\n"
        "  title = {CO2 Electroreduction},\n"
        "  author = {Lee, Alice},\n"
        "  journal = {JACS},\n"
        "  year = {2024},\n"
        "  doi = {10.1021/jacs.5c05017}\n"
        "}\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "out"

    # 1. extract
    assert cli.main(["extract", str(bib), "--output-dir", str(out_dir), "--yes", "--json"]) == 0
    ext_res = json.loads(capsys.readouterr().out)
    assert ext_res["ok"] is True and ext_res["total"] == 1
    proj_dir = Path(ext_res["project_dir"])

    # 2. validate (mocked metadata lookup)
    monkeypatch.setattr(
        validate_mod,
        "fetch_metadata",
        lambda doi, ua=None, cfg=None: {
            "title": "CO2 Electroreduction",
            "authors_list": [{"family": "Lee", "given": "Alice"}],
            "year": 2024,
            "journal": "Journal of the American Chemical Society",
            "member_id": "316",
            "volume": "146",
            "pages": "1-10",
        },
    )
    assert cli.main(["validate", str(proj_dir), "--no-oa", "--json"]) == 0
    val_res = json.loads(capsys.readouterr().out)
    assert val_res["ok"] is True and val_res["summary"]["verified"] == 1

    # 3. run --dry-run
    assert cli.main(["run", str(bib), "--output-dir", str(out_dir), "--dry-run", "--no-oa", "--json"]) == 0
    dry_res = json.loads(capsys.readouterr().out)
    assert dry_res["ok"] is True and dry_res["dry_run"] is True and dry_res["total_refs"] == 1

    # 4. status
    assert cli.main(["status", str(proj_dir), "--json"]) == 0
    st_res = json.loads(capsys.readouterr().out)
    assert st_res["ok"] is True and st_res["total"] == 1

    # 5. export
    assert cli.main(["export", str(proj_dir), "--format", "zotero-rdf,bib,ris,md,json", "--json"]) == 0
    exp_res = json.loads(capsys.readouterr().out)
    assert exp_res["ok"] is True
    for fmt_key in ("zotero-rdf", "bib", "ris", "md", "json"):
        assert Path(exp_res["exported"][fmt_key]).is_file()


def test_cli_reuses_ordered_batch_and_rejects_reassigned_reference_ids(tmp_path, monkeypatch, capsys):
    batch = tmp_path / "papers.txt"
    output_dir = tmp_path / "out"
    raw_path = output_dir / "papers" / "refs_raw.json"
    args = [str(batch), "--output-dir", str(output_dir), "--json"]
    monkeypatch.setattr(cli, "validate_references", lambda raw, **kwargs: raw)

    batch.write_text("10.1000/first\n", encoding="utf-8")
    assert cli.main(["extract", *args]) == 0
    capsys.readouterr()

    batch.write_text("10.1000/first\n10.1000/second\n", encoding="utf-8")
    assert cli.main(["run", *args, "--dry-run", "--no-oa"]) == 0
    assert json.loads(capsys.readouterr().out)["total_refs"] == 2
    saved = raw_path.read_text(encoding="utf-8")
    assert [ref["doi"] for ref in json.loads(saved)["references"]] == ["10.1000/first", "10.1000/second"]

    batch.write_text("10.1000/second\n10.1000/first\n", encoding="utf-8")
    for command in ("run", "extract"):
        assert cli.main([command, *args, "--yes"]) == 2
        assert "new output directory" in json.loads(capsys.readouterr().out)["error"]
        assert raw_path.read_text(encoding="utf-8") == saved


def test_cli_single_doi_cannot_reuse_mode_a_reference_project(tmp_path, capsys):
    project_dir = tmp_path / "parent"
    project_dir.mkdir()
    raw_path = project_dir / "refs_raw.json"
    cached = {"parent_doi": "10.1000/parent", "references": [{"id": 1, "doi": "10.1000/old"}]}
    raw_path.write_text(json.dumps(cached), encoding="utf-8")

    args = ["run", "10.1000/parent", "--single", "--output-dir", str(tmp_path), "--json"]
    assert cli.main(args) == 2
    assert "new output directory" in json.loads(capsys.readouterr().out)["error"]
    assert json.loads(raw_path.read_text(encoding="utf-8")) == cached


# ── 2. Backward-Compatible Thin Skill Wrappers ───────────────────────────────

def test_skill_wrappers_preserve_v041_symbols_and_forward_flags(tmp_path, monkeypatch, capsys):
    import _config
    import download_refs
    import extract_refs
    import run_ref_downloader
    import validate_refs

    # _config.py preserves symbols & forwards monkeypatched EXAMPLE_TOML / LOCAL_TOML
    for sym in (
        "Config",
        "CrossrefConfig",
        "ZoteroConfig",
        "BrowserConfig",
        "InstitutionConfig",
        "UserConfig",
        "PLACEHOLDER_MAILTO",
        "EXAMPLE_TOML",
        "LOCAL_TOML",
        "load_config",
        "user_agent_from",
        "warn_if_placeholder_mailto",
        "__version__",
        "APP_NAME",
    ):
        assert hasattr(_config, sym)

    ex = tmp_path / "ex.toml"
    loc = tmp_path / "loc.toml"
    ex.write_text('[crossref]\nmailto = "ex@org.edu"\n', encoding="utf-8")
    loc.write_text('[crossref]\nmailto = "loc@org.edu"\n', encoding="utf-8")
    monkeypatch.setattr(_config, "EXAMPLE_TOML", ex)
    monkeypatch.setattr(_config, "LOCAL_TOML", loc)
    monkeypatch.delenv("REF_DOWNLOADER_MAILTO", raising=False)
    monkeypatch.delenv("REF_DOWNLOADER_CONFIG", raising=False)
    assert _config.load_config().crossref.mailto == "loc@org.edu"

    # validate_refs.py symbols & 1/2/3-arg detect_publisher
    assert validate_refs.detect_publisher("10.1021/jacs.5c05017") == "acs"
    assert validate_refs.detect_publisher("10.99999/x", "Nature Communications") == "nature"
    assert validate_refs.detect_publisher("10.99999/x", "Unknown", member_id="311") == "wiley"
    for sym in ("PUBLISHER_MAP", "JOURNAL_PUBLISHER_MAP", "JOURNAL_SHORT", "shorten_journal", "make_label", "extract_year", "validate_one"):
        assert hasattr(validate_refs, sym)

    # extract_refs.py & run_ref_downloader.py symbols & flag parsing
    for sym in ("looks_like_doi", "doi_to_project_name", "extract_references", "resolve_input"):
        assert hasattr(extract_refs, sym)
        assert hasattr(run_ref_downloader, sym)

    ext_args = extract_refs.build_parser().parse_args(
        ["10.1021/test", "--config", "c.toml", "--pdf-path", "p.pdf", "--yes", "--auto", "--fail-fast", "--json"]
    )
    assert ext_args.config == "c.toml" and ext_args.pdf_path == "p.pdf"
    assert ext_args.yes and ext_args.auto and ext_args.fail_fast and ext_args.json

    val_args = validate_refs.build_parser().parse_args(
        ["proj", "--config", "c.toml", "--yes", "--auto", "--fail-fast", "--json"]
    )
    assert val_args.config == "c.toml" and val_args.yes and val_args.auto and val_args.fail_fast and val_args.json

    dl_args = download_refs.build_parser().parse_args(
        ["proj", "--config", "c.toml", "--yes", "--auto", "--fail-fast", "--json"]
    )
    assert dl_args.config == "c.toml" and dl_args.yes and dl_args.auto and dl_args.fail_fast and dl_args.json

    run_args = run_ref_downloader.parse_args(
        ["10.1021/test", "--config", "c.toml", "--yes", "--auto", "--fail-fast", "--json"]
    )
    assert run_args.config == "c.toml" and run_args.yes and run_args.auto and run_args.fail_fast and run_args.json


# ── 3. Lightweight GUI (FastAPI + SSE + Offline SPA + pywebview) ─────────────

def test_gui_static_spa_has_zero_cdn_and_bundled_alpine(tmp_path):
    cfg_path = tmp_path / "gui_local.toml"
    app = create_app(config_path=cfg_path)
    with TestClient(app) as client:
        r_index = client.get("/")
        assert r_index.status_code == 200
        html = r_index.text
        assert "/static/alpine.min.js" in html
        # Zero external CDN links in script/link tags
        assert not re.search(r"<(?:script|link)[^>]+(?:https?://|//)", html, re.IGNORECASE)
        for cdn in ("jsdelivr", "unpkg", "cdnjs", "cloudflare.com", "googleapis.com"):
            assert cdn not in html.lower()

        r_js = client.get("/static/alpine.min.js")
        assert r_js.status_code == 200
        assert "3.14.8" in r_js.text
        assert "Alpine" in r_js.text


def test_gui_rest_endpoints_and_sse_stream(tmp_path, monkeypatch):
    cfg_path = tmp_path / "gui_local.toml"
    cfg_path.write_text('[crossref]\nmailto = "gui@example.org"\n', encoding="utf-8")
    app = create_app(config_path=cfg_path)

    monkeypatch.setattr(
        validate_mod,
        "fetch_metadata",
        lambda doi, ua=None, cfg=None: {
            "title": "GUI Preview Paper",
            "authors_list": [{"family": "Kim", "given": "J"}],
            "year": 2024,
            "journal": "Nature Energy",
            "member_id": "297",
        },
    )

    bib = tmp_path / "preview.bib"
    bib.write_text(
        "@article{Kim2024,\n"
        "  title = {GUI Preview Paper},\n"
        "  author = {Kim, J},\n"
        "  journal = {Nature Energy},\n"
        "  year = {2024},\n"
        "  doi = {10.1038/s41560-024-00001-1}\n"
        "}\n",
        encoding="utf-8",
    )

    with TestClient(app) as client:
        # Config GET & PUT
        r_cfg = client.get("/api/config")
        assert r_cfg.status_code == 200
        assert r_cfg.json()["config"]["crossref"]["mailto"] == "gui@example.org"

        r_put = client.put("/api/config", json={"crossref": {"mailto": "updated@example.org"}})
        assert r_put.status_code == 200
        assert r_put.json()["config"]["crossref"]["mailto"] == "updated@example.org"

        # Doctor offline
        r_doc = client.get("/api/doctor?offline=true")
        assert r_doc.status_code == 200
        assert r_doc.json()["network"]["bypass_clash_for_publishers"] is True

        # Preview
        r_prev = client.post(
            "/api/preview",
            json={"input": str(bib), "output_dir": str(tmp_path / "out"), "no_oa": True},
        )
        assert r_prev.status_code == 200
        prev_data = r_prev.json()
        assert prev_data["ok"] is True
        assert len(prev_data["refs"]) == 1
        assert prev_data["refs"][0]["tier"] == "stable"
        proj_dir = prev_data["project_dir"]

        # Dry-run via /api/run + /api/state
        r_run = client.post("/api/run", json={"project_dir": proj_dir, "dry_run": True})
        assert r_run.status_code == 200
        assert r_run.json()["ok"] is True
        # Wait briefly for background dry_run task completion
        import time

        for _ in range(20):
            st = client.get("/api/state").json()
            if st["run_state"] in ("completed", "stopped", "error"):
                break
            time.sleep(0.05)

        # Control endpoints
        assert client.post("/api/focus/1").status_code == 200
        assert client.post("/api/pause").status_code == 200
        assert client.post("/api/resume").status_code == 200
        assert client.post("/api/stop").status_code == 200

        # HITL resolve (404 when none pending, 200 when pending future registered)
        assert client.post("/api/hitl/nonexistent", json={"action": "retry"}).status_code == 404
        mgr = app.state.session_manager
        from ref_downloader.queues.manual import GUIInteractionChannel

        mgr.interaction_channel = GUIInteractionChannel(mgr.event_bus)
        fut = mgr.loop.create_future()
        mgr.interaction_channel._pending["req123"] = fut
        r_hitl = client.post("/api/hitl/req123", json={"action": "retry"})
        assert r_hitl.status_code == 200 and r_hitl.json()["action"] == "retry"

        # Mark no-SI persists to config_path
        r_nosi = client.post("/api/mark-no-si/10.1038/s41560-024-00001-1")
        assert r_nosi.status_code == 200
        assert "10.1038/s41560-024-00001-1" in r_nosi.json()["verified_no_si_dois"]

        # Retry endpoint
        r_retry = client.post("/api/retry", json={"project_dir": proj_dir})
        assert r_retry.status_code == 200

        # Export endpoint
        r_exp = client.post("/api/export", json={"project_dir": proj_dir, "formats": ["zotero-rdf", "bib", "json"]})
        assert r_exp.status_code == 200
        assert Path(r_exp.json()["exported"]["zotero-rdf"]).is_file()

        # SSE stream (?once=true emits state event cleanly)
        r_sse = client.get("/api/events?once=true")
        assert r_sse.status_code == 200
        assert "event: state" in r_sse.text


def test_gui_desktop_isolated_webview2_and_port0_handshake(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalApp"))
    wv_dir = desktop.resolve_webview2_storage_dir()
    assert wv_dir == tmp_path / "LocalApp" / "ref-downloader" / "webview2"
    assert "Edge\\User Data" not in str(wv_dir)

    captured: dict[str, Any] = {}

    class _FakeWebviewModule(types.ModuleType):
        OPEN_DIALOG = 10
        FOLDER_DIALOG = 20

        @staticmethod
        def create_window(title, url, **kwargs):
            captured["title"] = title
            captured["url"] = url
            captured["kwargs"] = kwargs
            return object()

        @staticmethod
        def start(**kwargs):
            captured["start_kwargs"] = kwargs

    monkeypatch.setitem(sys.modules, "webview", _FakeWebviewModule("webview"))
    cfg_path = tmp_path / "desktop_local.toml"
    desktop.launch_gui(host="127.0.0.1", port=0, headless_server=False, config_path=cfg_path)

    m = re.match(r"^http://127\.0\.0\.1:(\d+)/$", captured["url"])
    assert m is not None and int(m.group(1)) > 0
    assert captured["start_kwargs"]["private_mode"] is False
    assert captured["start_kwargs"]["storage_path"] == str(wv_dir)
    if sys.platform == "win32":
        assert captured["start_kwargs"]["gui"] == "edgechromium"
