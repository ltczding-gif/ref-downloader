"""Offline regression tests for v0.5.0 Zotero, workflow, browser, publisher, GUI, and cross-platform fixes."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import fitz
import pytest

from ref_downloader.config import Config, load_config
from ref_downloader.pipeline import inputs as inputs_mod
from ref_downloader.zotero import dedup as dedup_mod


def _pdf_bytes(text: str = "Article title\nDOI: 10.1/x\nAbstract") -> bytes:
    doc = fitz.open()
    try:
        page = doc.new_page()
        page.insert_text((72, 72), text)
        return doc.tobytes()
    finally:
        doc.close()


def _make_zotero_db(db_path: Path, rows: list[tuple[int, str, str, list[str]]]) -> None:
    """rows: (parent_item_id, parent_key, doi, [attachment paths])."""
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE items (itemID INTEGER PRIMARY KEY, key TEXT NOT NULL);
        CREATE TABLE deletedItems (itemID INTEGER PRIMARY KEY);
        CREATE TABLE fields (fieldID INTEGER PRIMARY KEY, fieldName TEXT NOT NULL);
        CREATE TABLE itemDataValues (valueID INTEGER PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE itemData (itemID INTEGER NOT NULL, fieldID INTEGER NOT NULL, valueID INTEGER NOT NULL);
        CREATE TABLE creators (creatorID INTEGER PRIMARY KEY, firstName TEXT, lastName TEXT);
        CREATE TABLE itemCreators (itemID INTEGER NOT NULL, creatorID INTEGER NOT NULL, orderIndex INTEGER NOT NULL);
        CREATE TABLE itemAttachments (itemID INTEGER PRIMARY KEY, parentItemID INTEGER, contentType TEXT, path TEXT);
        CREATE TABLE collections (collectionID INTEGER PRIMARY KEY, collectionName TEXT NOT NULL);
        CREATE TABLE deletedCollections (collectionID INTEGER PRIMARY KEY);
        CREATE TABLE collectionItems (collectionID INTEGER NOT NULL, itemID INTEGER NOT NULL);
        INSERT INTO fields VALUES (1, 'DOI'), (2, 'title');
        """
    )
    val_id = 1
    att_id = 1000
    for parent_id, parent_key, doi, atts in rows:
        conn.execute("INSERT INTO items VALUES (?, ?)", (parent_id, parent_key))
        conn.execute("INSERT INTO itemDataValues VALUES (?, ?)", (val_id, doi))
        conn.execute("INSERT INTO itemData VALUES (?, 1, ?)", (parent_id, val_id))
        val_id += 1
        for path in atts:
            att_id += 1
            conn.execute("INSERT INTO items VALUES (?, ?)", (att_id, f"ATT{att_id}"))
            conn.execute(
                "INSERT INTO itemAttachments VALUES (?, ?, 'application/pdf', ?)",
                (att_id, parent_id, path),
            )
    conn.commit()
    conn.close()


# ── Zotero linked files relative to base attachment directory ─────────────────

def test_zotero_attachments_prefix_resolves_against_base_dir(tmp_path):
    base = tmp_path / "linked_base"
    (base / "linked_pdfs").mkdir(parents=True)
    linked = base / "linked_pdfs" / "AuthorA - 2024 - Sample Paper.pdf"
    linked.write_bytes(_pdf_bytes())

    zdir = tmp_path / "Zotero"
    zdir.mkdir()
    db = zdir / "zotero.sqlite"
    _make_zotero_db(db, [(10, "P1", "10.1000/ABC.1", ["attachments:linked_pdfs/AuthorA - 2024 - Sample Paper.pdf"])])

    # Without a base dir the linked file cannot be resolved
    assert dedup_mod.index_zotero_pdfs(db, None, auto_detect_base=False) == {}
    # With an explicit base dir it resolves
    idx = dedup_mod.index_zotero_pdfs(db, None, base, auto_detect_base=False)
    assert idx == {"10.1000/abc.1": [linked]}


def test_zotero_base_dir_autodetect_from_prefs_js(tmp_path):
    base = tmp_path / "linked_base_dir"
    base.mkdir()
    zdir = tmp_path / "Zotero"
    zdir.mkdir()
    db = zdir / "zotero.sqlite"
    db.write_bytes(b"")
    other = tmp_path / "otherbase"
    other.mkdir()

    p_other = tmp_path / "prof_a" / "prefs.js"
    p_other.parent.mkdir()
    p_other.write_text(
        'user_pref("extensions.zotero.baseAttachmentPath", "%s");\n'
        'user_pref("extensions.zotero.dataDir", "%s");\n'
        % (str(other).replace("\\", "\\\\"), str(tmp_path / "nope").replace("\\", "\\\\")),
        encoding="utf-8",
    )
    p_match = tmp_path / "prof_b" / "prefs.js"
    p_match.parent.mkdir()
    p_match.write_text(
        'user_pref("extensions.zotero.baseAttachmentPath", "%s");\n'
        'user_pref("extensions.zotero.dataDir", "%s");\n'
        % (str(base).replace("\\", "\\\\"), str(zdir).replace("\\", "\\\\")),
        encoding="utf-8",
    )
    got = dedup_mod.detect_zotero_base_attachment_path(db, prefs_files=[p_other, p_match])
    assert got == base
    # No dataDir match -> first valid base dir is the fallback
    assert dedup_mod.detect_zotero_base_attachment_path(tmp_path / "x" / "zotero.sqlite", prefs_files=[p_other, p_match]) == other


def test_zotero_base_attachment_path_config_and_env(tmp_path, monkeypatch):
    cfg_file = tmp_path / "c.toml"
    cfg_file.write_text('[zotero]\nbase_attachment_path = "/data/linked_pdfs"\n', encoding="utf-8")
    monkeypatch.delenv("REF_DOWNLOADER_ZOTERO_BASE_ATTACHMENT_PATH", raising=False)
    cfg = load_config(cfg_file, example_toml=tmp_path / "none.toml", local_toml=tmp_path / "none2.toml")
    assert cfg.zotero.base_attachment_path == "/data/linked_pdfs"
    monkeypatch.setenv("REF_DOWNLOADER_ZOTERO_BASE_ATTACHMENT_PATH", "/data/other_linked")
    cfg2 = load_config(cfg_file, example_toml=tmp_path / "none.toml", local_toml=tmp_path / "none2.toml")
    assert cfg2.zotero.base_attachment_path == "/data/other_linked"


# ── SI filename classification uses token boundaries ──────────────────────────

@pytest.mark.parametrize(
    "name",
    [
        "AuthorA - 2024 - transport and storage supply chains.pdf",
        "AuthorB - 2025 - one-size-fits-all solution.pdf",
        "AuthorC - 2023 - In-situ spectroscopy study.pdf",
        "AuthorD - 2022 - Supported catalyst atoms.pdf",
        "AuthorE - 2021 - Si nanowire devices.pdf",
        "AuthorF - 2020 - Supporting electrolyte effects.pdf",
        "paper1.pdf",
    ],
)
def test_is_si_filename_rejects_false_positives(name):
    assert dedup_mod._is_si_filename(Path(name)) is False


@pytest.mark.parametrize(
    "name",
    [
        "ja6c11994_si_001.pdf",
        "41467_2026_70595_MOESM1_ESM.pdf",
        "41467_2026_70595_MOESM4_ESM.pdf",
        "1-s2.0-S0013468620301234-mmc1.pdf",
        "pone.0123456.s001.pdf",
        "paper1_SI.pdf",
        "c9ee01234a1-si.pdf",
        "Supporting Information.pdf",
        "Lee - 2020 - Supplementary Information.pdf",
        "anie202312345-sup-0001-misc_information.pdf",
    ],
)
def test_is_si_filename_detects_publisher_si(name):
    assert dedup_mod._is_si_filename(Path(name)) is True


def test_dedup_all_si_attachments_never_promoted_to_main(tmp_path):
    storage = tmp_path / "Zotero" / "storage"
    (storage / "ATT1001").mkdir(parents=True)
    (storage / "ATT1002").mkdir(parents=True)
    (storage / "ATT1001" / "41467_2026_70595_MOESM1_ESM.pdf").write_bytes(_pdf_bytes())
    (storage / "ATT1002" / "41467_2026_70595_MOESM4_ESM.pdf").write_bytes(_pdf_bytes())
    db = tmp_path / "Zotero" / "zotero.sqlite"
    _make_zotero_db(
        db,
        [(10, "P1", "10.1038/s41467-026-70595-w", [
            "storage:41467_2026_70595_MOESM1_ESM.pdf",
            "storage:41467_2026_70595_MOESM4_ESM.pdf",
        ])],
    )
    cfg = Config()
    cfg.zotero.db_path = str(db)
    refs = [{"id": 1, "label": "X2026_NatCommun", "doi": "10.1038/s41467-026-70595-w"}]
    proj = tmp_path / "proj"
    for mode in ("skip", "copy", "link"):
        res = dedup_mod.apply_zotero_dedup(refs, proj, cfg=cfg, mode=mode)
        dec = res["decisions"][1]
        assert dec["matched"] is True
        assert dec["skip_main"] is False, mode
        assert dec["dest_path"] is None
    assert not (proj / "main").exists()


# ── inputs: Zotero filename->DOI lookup is exact and snapshot is cached ────────

def test_resolve_doi_from_zotero_exact_basename_and_single_snapshot(tmp_path, monkeypatch):
    db = tmp_path / "zotero.sqlite"
    _make_zotero_db(
        db,
        [
            (10, "P1", "10.1000/eleven", ["storage:11.pdf"]),
            (20, "P2", "10.1000/one", ["attachments:sub/1.pdf"]),
        ],
    )
    inputs_mod._ZOTERO_FILENAME_DOI_CACHE.clear()
    copies = {"n": 0}
    real_copy2 = inputs_mod.shutil.copy2

    def _counting_copy2(src, dst, *a, **k):
        if str(src).endswith("zotero.sqlite"):
            copies["n"] += 1
        return real_copy2(src, dst, *a, **k)

    monkeypatch.setattr(inputs_mod.shutil, "copy2", _counting_copy2)
    assert inputs_mod.resolve_doi_from_zotero(tmp_path / "1.pdf", db) == "10.1000/one"
    assert inputs_mod.resolve_doi_from_zotero(tmp_path / "11.pdf", db) == "10.1000/eleven"
    assert inputs_mod.resolve_doi_from_zotero(tmp_path / "x_1.pdf", db) == ""
    assert copies["n"] == 1


# ── OA Tier 0: Beilstein ISSN, BMC Springer PDF, PLOS full slugs, Nature Gold OA ─

def test_oa_tier0_beilstein_bmc_plos_nature():
    from ref_downloader.pipeline import oa_fast_lane as oa_mod

    bjoc = oa_mod.deterministic_oa_urls({"doi": "10.3762/bjoc.17.1", "journal": "Beilstein J. Org. Chem."})
    assert bjoc[0][0] == "https://www.beilstein-journals.org/bjoc/content/pdf/1860-5397-17-1.pdf"

    bjnano = oa_mod.deterministic_oa_urls({"doi": "10.3762/bjnano.12.1"})
    assert bjnano[0][0] == "https://www.beilstein-journals.org/bjnano/content/pdf/2190-4286-12-1.pdf"

    bmc = oa_mod.deterministic_oa_urls({"doi": "10.1186/s13059-024-03185-y", "publisher": "bmc"})
    assert bmc[0][0] == "https://link.springer.com/content/pdf/10.1186/s13059-024-03185-y.pdf"
    assert all("nature.com" not in u for u, _, _ in bmc)

    plos_ppat = oa_mod.deterministic_oa_urls({"doi": "10.1371/journal.ppat.1008000"})
    assert "journals.plos.org/plospathogens/article/file" in plos_ppat[0][0]

    plos_pntd = oa_mod.deterministic_oa_urls({"doi": "10.1371/journal.pntd.0008000"})
    assert "journals.plos.org/plosntds/article/file" in plos_pntd[0][0]

    srep = oa_mod.deterministic_oa_urls({"doi": "10.1038/s41598-024-12345-6"})
    assert srep[0][0] == "https://www.nature.com/articles/s41598-024-12345-6.pdf"


# ── validate: stale cache invalidation + versioned arXiv DataCite fallback ────

def test_validate_invalidates_stale_cached_doi_and_falls_back_arxiv_version(monkeypatch):
    from ref_downloader.pipeline import validate as val_mod

    seen_urls: list[str] = []

    class _Client:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url: str):
            seen_urls.append(url)
            if "api.crossref.org/works/10.1021%2Fnew" in url:
                return type("R", (), {
                    "status_code": 200,
                    "json": lambda self: {
                        "message": {
                            "title": ["Brand New Paper"],
                            "container-title": ["JACS"],
                            "author": [{"family": "New", "given": "A"}],
                            "issued": {"date-parts": [[2025]]},
                        }
                    },
                })()
            if "api.datacite.org/dois/10.48550/arxiv.2303.08774" in url and "v2" not in url:
                return type("R", (), {
                    "status_code": 200,
                    "json": lambda self: {
                        "data": {
                            "attributes": {
                                "titles": [{"title": "GPT-4 Technical Report"}],
                                "creators": [{"familyName": "OpenAI", "givenName": ""}],
                                "publicationYear": 2023,
                                "publisher": "arXiv",
                            }
                        }
                    },
                })()
            return type("R", (), {"status_code": 404, "json": lambda self: {}})()

    monkeypatch.setattr(val_mod, "make_httpx_client", lambda url, cfg=None, **kw: _Client())

    existing = {
        "references": [
            {"id": 1, "doi": "10.1021/old", "status": "verified", "title": "Stale Old Paper"},
        ]
    }
    raw = {
        "references": [
            {"id": 1, "doi": "10.1021/new"},
            {"id": 2, "doi": "10.48550/arXiv.2303.08774v2"},
        ]
    }
    out = val_mod.validate_references(raw, existing_validated=existing, enrich_oa=False, rate_limit_delay=0.0)
    by_id = {r["id"]: r for r in out["references"]}
    assert by_id[1]["doi"] == "10.1021/new"
    assert by_id[1]["title"] == "Brand New Paper"
    assert by_id[2]["status"] == "verified"
    assert by_id[2]["title"] == "GPT-4 Technical Report"


# ── inputs: space-separated & comma-without-space multi-ID parsing ────────────

def test_inputs_multi_token_whitespace_and_nospace_comma():
    r1 = inputs_mod.resolve_batch_inputs(
        "10.1021/jacs.5c05017 10.1038/s41586-024-00001-1", resolve_network=False
    )
    assert r1["mode"] == "b"
    assert [it.doi for it in r1["items"]] == ["10.1021/jacs.5c05017", "10.1038/s41586-024-00001-1"]

    r2 = inputs_mod.resolve_batch_inputs(
        "10.1021/jacs.5c05017,10.1038/s41586-024-00001-1", resolve_network=False
    )
    assert r2["mode"] == "b"
    assert [it.doi for it in r2["items"]] == ["10.1021/jacs.5c05017", "10.1038/s41586-024-00001-1"]

    r3 = inputs_mod.resolve_batch_inputs("arXiv:2401.12345 PMID:38123456", resolve_network=False)
    assert r3["mode"] == "b"
    assert [it.kind for it in r3["items"]] == ["arxiv", "pmid"]


# ── export: RIS discovers disk SI + collapses newlines; postmortem dedupes ────

def test_export_ris_discovers_disk_si_and_sanitizes_newlines(tmp_path):
    from ref_downloader.export.bib_ris import export_ris
    from ref_downloader.export.report import export_postmortem_md

    (tmp_path / "main").mkdir()
    (tmp_path / "si").mkdir()
    (tmp_path / "main" / "01_Lee2024_Nat.pdf").write_bytes(_pdf_bytes())
    (tmp_path / "si" / "01_Lee2024_Nat_SI.pdf").write_bytes(_pdf_bytes())
    (tmp_path / "si" / "01_Lee2024_Nat_SI_2.xlsx").write_bytes(b"xlsx")

    refs = [{"id": 1, "label": "Lee2024_Nat", "doi": "10.1038/x", "title": "Line1\nLine2", "journal": "Nat\nEnergy"}]
    ris_path = export_ris(refs, [], tmp_path)
    ris_text = ris_path.read_text(encoding="utf-8")
    assert "TI  - Line1 Line2" in ris_text
    assert "JO  - Nat Energy" in ris_text
    assert "L1  - main/01_Lee2024_Nat.pdf" in ris_text
    assert "L1  - si/01_Lee2024_Nat_SI.pdf" in ris_text
    assert "L1  - si/01_Lee2024_Nat_SI_2.xlsx" in ris_text

    pm_path = export_postmortem_md(
        tmp_path,
        report_rows=[{"id": 1, "label": "Lee2024_Nat", "pdf_status": "failed (403)", "si_status": "manual_pending (403)"}],
    )
    pm_text = pm_path.read_text(encoding="utf-8")
    assert pm_text.count("[01] Lee2024_Nat") == 2  # once in Grouped Issues, once in Manual Pending (not duplicated in Grouped)


# ── GUI: health, strict config validation, empty ref_ids, HITL snapshot, SSE close ─

def test_gui_health_validation_hitl_details_and_eventbus_close(tmp_path):
    import asyncio
    from fastapi.testclient import TestClient
    from ref_downloader.events import EventBus
    from ref_downloader.gui.app import create_app
    from ref_downloader.queues.manual import GUIInteractionChannel

    cfg_path = tmp_path / "gui.toml"
    cfg_path.write_text('[crossref]\nmailto = "ok@example.org"\n', encoding="utf-8")
    app = create_app(config_path=cfg_path)

    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    (proj_dir / "refs_validated.json").write_text(
        '{"references": [{"id": 1, "doi": "10.1038/x", "status": "verified", "publisher": "nature"}]}',
        encoding="utf-8",
    )

    with TestClient(app) as client:
        r_health = client.get("/api/health")
        assert r_health.status_code == 200
        assert r_health.json()["ok"] is True

        # Invalid boolean/list/float types rejected with 400
        assert client.put("/api/config", json={"oa": {"enabled": "yes"}}).status_code == 400
        assert client.put("/api/config", json={"network": {"extra_bypass_domains": "a.com"}}).status_code == 400
        assert client.put("/api/config", json={"user": {"verified_no_si_dois": [123]}}).status_code == 400

        # Empty ref_ids and invalid layout rejected with 400
        assert client.post("/api/run", json={"project_dir": str(proj_dir), "ref_ids": []}).status_code == 400
        assert client.post("/api/run", json={"project_dir": str(proj_dir), "layout": "bogus"}).status_code == 400

        # Pending HITL details preserved in snapshot_state for SSE reconnect
        mgr = app.state.session_manager
        mgr.interaction_channel = GUIInteractionChannel(mgr.event_bus)
        fut = mgr.loop.create_future()
        mgr.interaction_channel._pending["h99"] = fut
        mgr.interaction_channel._payloads["h99"] = {
            "request_id": "h99",
            "hitl_kind": "sso_login",
            "publisher": "elsevier",
            "message": "Login needed",
        }
        snap = client.get("/api/state").json()
        assert snap["pending_hitl"] == ["h99"]
        assert snap["pending_hitl_details"][0]["publisher"] == "elsevier"
        assert client.post("/api/hitl/h99", json={"action": "continue"}).status_code == 200

    # EventBus.close() wakes SSE subscribers immediately
    async def _check_close_wakeup():
        bus = EventBus()
        q = bus.subscribe()
        bus.close()
        evt = await asyncio.wait_for(q.get(), timeout=1.0)
        assert evt.get("_closed") is True

    asyncio.run(_check_close_wakeup())


# ── PDF fallback handles (N)-numbered citations & multi-DOI blobs ─────────────

def test_pdf_extract_paren_numbered_and_multi_doi_blobs(tmp_path):
    from ref_downloader.pipeline import extract as ext_mod

    text = (
        "Introduction\nMain body text.\n"
        "References\n"
        "(1) Zhang, A. 2020, DOI: 10.1021/acscatal.0c00001. (2) Li, B. 2021, 10.1038/s41586-021-00002-x\n"
        "(3) Wang, C. 2022, 10.1016/j.joule.2022.01.003\n"
        "1. Wrapped line with multiple DOIs 10.1002/anie.202300004 and 10.1039/d3ee00005a\n"
    )
    pdf = tmp_path / "paren_refs.pdf"
    pdf.write_bytes(_pdf_bytes(text))
    refs = ext_mod.extract_refs_from_pdf(pdf, resolve_unstructured=False)
    dois = {r["doi"] for r in refs if r.get("doi")}
    assert dois == {
        "10.1021/acscatal.0c00001",
        "10.1038/s41586-021-00002-x",
        "10.1016/j.joule.2022.01.003",
        "10.1002/anie.202300004",
        "10.1039/d3ee00005a",
    }


# ── URL query/fragment strip, zero-width, SICI DOIs, CSV UTF-8 BOM ────────────

def test_doi_normalization_sici_and_csv_bom(tmp_path):
    from ref_downloader.models import canonicalize_doi_input

    assert canonicalize_doi_input("https://doi.org/10.1021/jacs.9b05532?via=ihub") == "10.1021/jacs.9b05532"
    assert canonicalize_doi_input("\u200b10.1093/nsr/nwaf488\ufeff") == "10.1093/nsr/nwaf488"

    t1 = inputs_mod.parse_identifier_token(
        "https://pubs.acs.org/doi/pdf/10.1021/acscatal.9b05532?ref=article_openPDF"
    )
    assert t1.kind == "doi" and t1.doi == "10.1021/acscatal.9b05532"

    t2 = inputs_mod.parse_identifier_token(
        "https://onlinelibrary.wiley.com/doi/full/10.1002/anie.201508851#tab-1"
    )
    assert t2.kind == "doi" and t2.doi == "10.1002/anie.201508851"

    t3 = inputs_mod.parse_identifier_token("\u200b10.1093/nsr/nwaf488\ufeff")
    assert t3.kind == "doi" and t3.doi == "10.1093/nsr/nwaf488"

    sici = "10.1002/(SICI)1097-4628(19960103)59:1<1::AID-APP1>3.0.CO;2-5"
    txt_items = inputs_mod.parse_text_or_csv_list(f"{sici}\n", is_csv=False)
    assert len(txt_items) == 1
    assert txt_items[0].kind == "doi"
    assert txt_items[0].doi == sici.lower()

    # SICI embedded in noisy line and HTML-tag safety
    t_sici_emb = inputs_mod.parse_identifier_token(f"See ref {sici} for details")
    assert t_sici_emb.kind == "doi" and t_sici_emb.doi == sici.lower()
    t_html = inputs_mod.parse_identifier_token("<span>10.1021/jacs.5c05017</span>")
    assert t_html.kind == "doi" and t_html.doi == "10.1021/jacs.5c05017"

    # Single SICI passed to resolve_batch_inputs must NOT be split on `;`
    res_sici = inputs_mod.resolve_batch_inputs(sici, mode="b", resolve_network=False)
    assert len(res_sici["items"]) == 1 and res_sici["items"][0].doi == sici.lower()

    # CSV with UTF-8 BOM
    csv_file = tmp_path / "bom.csv"
    csv_file.write_bytes(b"\xef\xbb\xbfdoi,title,year\n10.1038/s41586-023-06939-z,Plastics,2024\n")
    csv_items = inputs_mod.parse_text_or_csv_list(csv_file)
    assert len(csv_items) == 1
    assert csv_items[0].kind == "doi" and csv_items[0].doi == "10.1038/s41586-023-06939-z"


# ── extract_refs.py PDF resolution & nested `<proj>_refs/<proj>` lookup ───────

def test_extract_wrapper_pdf_and_nested_project_lookup(tmp_path, monkeypatch):
    import extract_refs
    from ref_downloader import cli
    from ref_downloader.pipeline import validate as val_mod

    # 1. Nested <proj>_refs/<proj> resolution matches SKILL.md workflow
    monkeypatch.chdir(tmp_path)
    nested = tmp_path / "jacs.5c05017_refs" / "jacs.5c05017"
    nested.mkdir(parents=True)
    (nested / "refs_raw.json").write_text('{"references": []}', encoding="utf-8")
    (nested / "refs_validated.json").write_text('{"references": []}', encoding="utf-8")

    pdir, raw_p, val_p = val_mod.resolve_input("jacs.5c05017")
    assert pdir == Path("jacs.5c05017_refs/jacs.5c05017") and raw_p.is_file()
    vdir, vp = cli._resolve_validated_project("jacs.5c05017")
    assert vdir == Path("jacs.5c05017_refs/jacs.5c05017") and vp.is_file()
    assert cli._resolve_project_dir("jacs.5c05017") == Path("jacs.5c05017_refs/jacs.5c05017")

    # 2. extract_refs.py resolves local PDF -> parent DOI instead of passing raw path
    pdf = tmp_path / "sample.pdf"
    pdf.write_bytes(_pdf_bytes("Paper Title\nDOI: 10.1021/jacs.5c05017\nAbstract"))
    seen: dict[str, object] = {}

    def _fake_extract(parent_doi, ua=None, *, pdf_path=None, cfg=None):
        seen["doi"] = parent_doi
        seen["pdf_path"] = pdf_path
        return {"parent_doi": parent_doi, "total": 0, "with_doi": 0, "without_doi": 0, "references": []}

    monkeypatch.setattr(extract_refs, "extract_references", _fake_extract)
    out_dir = tmp_path / "ext_out"
    extract_refs.main([str(pdf), "--output-dir", str(out_dir), "--yes", "--json"])
    assert seen["doi"] == "10.1021/jacs.5c05017"
    assert seen["pdf_path"] == pdf.resolve()


# ── network.py bare host:port proxy & IPv6 handling ───────────────────────────

def test_network_proxy_scheme_and_ipv6():
    from ref_downloader import network as net_mod
    from ref_downloader.config import Config, NetworkConfig

    cfg = Config(network=NetworkConfig(api_proxy="127.0.0.1:7897"))
    proxy_url, warn = net_mod.resolve_api_proxy(cfg)
    assert proxy_url == "http://127.0.0.1:7897"
    assert warn is None
    with net_mod.make_httpx_client("https://api.crossref.org/works", cfg) as client:
        assert client is not None

    assert net_mod.extract_host("2001:db8::1") == "2001:db8::1"
    assert net_mod._normalize_domain_entry("[2001:db8::1]:8080") == "2001:db8::1"
    assert net_mod.should_bypass_proxy("http://[0:0:0:0:0:0:0:1]:8000/") is True
    assert net_mod.should_bypass_proxy("http://127.0.0.5:9000/") is True


# ── Cross-drive Zotero RDF uses file:/// URI instead of bare absolute paths ───

def test_rdf_cross_drive_fallback_uses_file_uri(tmp_path, monkeypatch):
    from ref_downloader.zotero import rdf_export

    f = tmp_path / "SamplePaper.pdf"
    f.write_bytes(_pdf_bytes())

    def _raise_relpath(a, b):
        raise ValueError("path is on a different mount")

    monkeypatch.setattr(rdf_export.os.path, "relpath", _raise_relpath)
    res = rdf_export._relative_resource_path(f, tmp_path)
    assert res.startswith("file:///")
    assert res.endswith("/SamplePaper.pdf")


# ── Browser lifecycle, Cloudflare wait/reason, auth false-positives, cookies ──

def test_close_extra_pages_preserves_preexisting_tabs(tmp_path):
    import asyncio
    from ref_downloader.browser import capture

    class _P:
        def __init__(self, u: str):
            self.url, self.closed = u, False

        def is_closed(self):
            return self.closed

        async def close(self):
            self.closed = True

        def on(self, *a):
            pass

        def remove_listener(self, *a):
            pass

        async def goto(self, u, **k):
            self.url = u

        async def wait_for_timeout(self, ms):
            pass

        async def title(self):
            return "T"

        async def evaluate(self, *a):
            return {}

        def locator(self, *a):
            class _L:
                async def count(self):
                    return 0

            l = _L()
            l.first = l
            return l

    class _Ctx:
        def __init__(self, ps):
            self.pages = ps

        class request:
            @staticmethod
            async def get(*a, **k):
                raise RuntimeError("skip")

        async def new_cdp_session(self, p):
            raise RuntimeError("skip")

    manual_p = _P("https://onlinelibrary.wiley.com/doi/10.1002/1")
    next_p = _P("about:blank")
    ctx = _Ctx([manual_p, next_p])
    asyncio.run(
        capture.try_direct_pdf(
            next_p, ctx, "https://pubs.acs.org/doi/10.1021/2", tmp_path / "x.pdf"
        )
    )
    assert manual_p.closed is False


def test_barriers_cloudflare_and_auth_no_false_positives(tmp_path):
    import asyncio
    from ref_downloader.browser import barriers, capture, session
    from ref_downloader.config import InstitutionConfig

    # handle_access_barrier polls & preserves cloudflare_challenge_page for Edge->Cloak routing
    class _CFPage:
        url = "https://onlinelibrary.wiley.com/doi/pdfdirect/10.1002/anie.1"

        def __init__(self):
            self.waits = 0

        async def title(self):
            return "Just a moment..."

        async def evaluate(self, *a):
            return {
                "title": "Just a moment...",
                "bodyText": "Verify you are human. Ray ID: 1234",
                "html": "<html>cloudflare</html>",
            }

        async def wait_for_timeout(self, ms):
            self.waits += 1
            await asyncio.sleep(0)

        def locator(self, *a):
            class _L:
                async def count(self):
                    return 0

            return _L()

    cfp = _CFPage()
    with pytest.raises(barriers.ManualInterventionRequired) as exc_info:
        asyncio.run(barriers.handle_access_barrier(cfp, "main_pdf", timeout=50))
    assert exc_info.value.reason == "cloudflare_challenge_page"
    assert session.should_switch_backend("edge", exc_info.value.reason, cloak_available=True) == "cloak"
    assert cfp.waits >= 1

    # Normal article with 'challenges' in URL + cdnjs.cloudflare.com MathJax is NOT Cloudflare
    class _NormalPage:
        url = "https://www.frontiersin.org/articles/10.3389/fchem.2020.00001/challenges-in-electrocatalysis/full"

        async def title(self):
            return "Challenges in Electrocatalysis"

        async def evaluate(self, *a):
            return {
                "title": "Challenges in Electrocatalysis",
                "bodyText": "Abstract: electrocatalysis challenges...",
                "html": '<script src="https://cdnjs.cloudflare.com/ajax/libs/mathjax/2.7.5/MathJax.js"></script>',
            }

        def locator(self, *a):
            class _L:
                async def count(self):
                    return 0

            return _L()

    assert asyncio.run(barriers.inspect_access_barrier(_NormalPage(), stage="main_pdf")) is None

    # auth_hosts checked strictly on hostname; auth_page_titles strictly on title; real PDFs not rejected
    inst = InstitutionConfig(auth_hosts=["sso.example.edu"], auth_page_titles=["Example University"])
    assert (
        barriers.detect_institutional_auth_redirect(
            "https://pubs.acs.org/doi/10.1021/jacs.1?idp=sso.example.edu", "JACS", cfg=inst
        )
        is None
    )
    assert (
        barriers.detect_institutional_auth_redirect(
            "https://www.sciencedirect.com/science/article/pii/S1",
            "Joule",
            "Access provided by Example University",
            cfg=inst,
        )
        is None
    )
    assert (
        barriers.detect_institutional_auth_redirect(
            "https://sso.example.edu/login", "Login", cfg=inst
        )["reason"]
        == "institution_auth_redirect"
    )
    pdf_path = tmp_path / "inst_paper.pdf"
    raw_pdf = _pdf_bytes("Example University Department of Chemistry\nDOI: 10.1021/x\nAbstract\nIntroduction")
    if len(raw_pdf) < 6000:
        raw_pdf = raw_pdf.replace(b"%%EOF", b"\n% " + (b"0123456789ABCDEF" * 400) + b"\n%%EOF")
    pdf_path.write_bytes(raw_pdf)
    ok, reason = capture.looks_like_valid_pdf(pdf_path, stage="main_pdf", institution_cfg=inst)
    assert ok is True, reason


def test_cloak_transfer_host_cookies_and_per_cookie_fallback():
    import asyncio
    from ref_downloader.browser import cloak

    class _Src:
        async def cookies(self):
            return [
                {"name": "__Host-sid", "value": "v1", "domain": "pubs.acs.org", "path": "/"},
                {"name": "bad", "value": "v2", "domain": "pubs.acs.org", "path": "/"},
                {"name": "good", "value": "v3", "domain": "pubs.acs.org", "path": "/"},
                {"name": "sso", "value": "secret", "domain": "sso.uni.edu", "path": "/"},
            ]

    added: list[dict] = []

    class _Dst:
        async def add_cookies(self, items):
            if any(c.get("name") == "bad" for c in items):
                raise RuntimeError("bad cookie")
            for c in items:
                if c.get("name", "").startswith("__Host-") and "domain" in c:
                    raise RuntimeError("__Host- cannot have domain")
            added.extend(items)

    n = asyncio.run(cloak.transfer_non_auth_cookies(_Src(), _Dst(), auth_hosts=["sso.uni.edu"]))
    assert n == 2
    names = {c["name"] for c in added}
    assert names == {"__Host-sid", "good"}
    host_c = next(c for c in added if c["name"] == "__Host-sid")
    assert "domain" not in host_c and host_c["url"] == "https://pubs.acs.org/"


# ── Publishers URLs, SI asset whitelist, registry anti-hijack, Elsevier/OJS/CCS ─

def test_url_asset_extension_whitelist_and_content_type_pdf():
    from ref_downloader.publishers import urls

    for u in (
        "https://www.science.org/doi/suppl/10.1126/science.abc1234",
        "https://journals.aps.org/prl/supplemental/10.1103/PhysRevLett.116.061102",
        "https://www.tandfonline.com/doi/suppl/10.1080/01496395.2020.1712345",
        "https://doi.org/10.1371/journal.pone.0123456.s001",
        "https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber=12345",
    ):
        assert urls.url_asset_extension(u) == "", u
        assert urls.is_non_pdf_asset_url(u) is False, u

    assert urls.url_asset_extension("https://example.org/files/data.xlsx") == ".xlsx"
    assert urls.is_non_pdf_asset_url("https://example.org/files/data.xlsx") is True
    assert urls.content_type_to_asset_ext("application/pdf; charset=binary") == ".pdf"


def test_url_builders_and_registry_anti_hijack():
    from ref_downloader.publishers import registry, urls

    # arXiv mixed-case, eLife versioned, ChemRxiv, Beilstein ISSN, PRXLife, 10.1101 medRxiv/CSHL
    assert urls.direct_pdf_url("10.48550/arXiv.2401.12345", "arxiv") == "https://arxiv.org/pdf/2401.12345"
    assert urls.direct_pdf_url("10.7554/eLife.91234.2", "elife") == "https://elifesciences.org/articles/91234.pdf"
    assert urls.article_url("10.26434/chemrxiv-2024-abcde", "chemrxiv") == "https://doi.org/10.26434/chemrxiv-2024-abcde"
    assert urls.beilstein_urls_from_doi("10.3762/bjoc.16.178")[0] == "https://www.beilstein-journals.org/bjoc/content/pdf/1860-5397-16-178.pdf"
    assert urls.aps_journal_slug_from_doi("10.1103/PRXLife.2.013001") == "prxlife"
    assert registry.detect_publisher("10.1101/2021.05.01.21256123", "medRxiv") == "medrxiv"
    assert registry.detect_publisher("10.1101/2021.05.01.21256123", "") == "biorxiv"
    assert registry.detect_publisher("10.1101/gad.349123.121", "Genes & Development") == "unknown"

    # host dot-boundary, Springer 10.1007 Nat. Hazards, 10.4028 AMR, shorten_journal
    assert registry.detect_platform(url="https://www.electrochemicalscience.org/article/S1") == "longtail"
    assert registry.detect_platform(url="https://iopscience.org/article/10.1088/1") == "iop"
    assert registry.detect_publisher("10.1007/s11069-023-06000-1", "Nat. Hazards", member_id="297") == "springer"
    assert urls.direct_pdf_url("10.1007/s11069-023-06000-1", "nature") == "https://link.springer.com/content/pdf/10.1007/s11069-023-06000-1.pdf"
    assert registry.detect_publisher("10.4028/www.scientific.net/AMR.1.1", "Adv. Mater. Res.") == "unknown"
    assert registry.shorten_journal("Surface Science Advances") == "SSA"
    assert registry.shorten_journal("Science and Technology of Advanced Materials") == "SATOAM"
    assert registry.shorten_journal("Micro & Nano Letters") == "MNL"


def test_si_boundaries_ccs_html_guard_elsevier_pii_and_ojs(tmp_path):
    import asyncio
    from ref_downloader.publishers import atypon, elsevier, generic, ojs_cn, urls

    # Silicon -si- main PDFs allowed; supported/supply PDFs & badge-si-2x.png rejected as SI; #frag rejected
    assert urls.is_blocked_pdf_response_url(
        "https://www.cambridge.org/core/services/aop-cambridge-core/content/view/S1/high-capacity-si-based-anodes.pdf",
        "main_pdf",
    ) is False
    assert urls.is_blocked_pdf_response_url("https://example.org/files/paper_si_001.pdf", "main_pdf") is True

    rel = "https://www.cambridge.org/core/services/aop-cambridge-core/content/view/S1/supported-pt-catalysts.pdf"
    assert generic.is_probable_si_anchor(rel, "Download PDF", "cup") is False
    assert generic.si_link_score(rel, "cup", "Download PDF") == 0
    assert generic.extract_si_links_from_html('<img src="/static/badge-si-2x.png">', "https://www.nature.com/articles/s1", "nature") == []
    assert urls.normalize_si_link("https://www.example.com/paper.pdf", "#supplementary") is None

    # Wiley DOI containing 'suppl' not rejected
    cands, rej = atypon.filter_wiley_main_pdf_candidates(
        ["https://onlinelibrary.wiley.com/doi/pdfdirect/10.1002/suppl.2020001"],
        "https://onlinelibrary.wiley.com/doi/10.1002/suppl.2020001",
        "10.1002/suppl.2020001",
    )
    assert len(cands) == 1 and rej == []

    # CCS SI rejects HTML challenge response instead of saving as .docx
    class _FakeCCSPage:
        url = "https://www.chinesechemsoc.org/doi/suppl/10.31635/test"
        def on(self, *a): pass
        def remove_listener(self, *a): pass
        async def goto(self, *a, **k): pass
        async def wait_for_timeout(self, ms): pass
        async def title(self): return "CCS"
        def locator(self, *a):
            class _L:
                async def count(self): return 0
            return _L()
        async def evaluate(self, script, arg=None):
            if "outerHTML" in script:
                return {"title": "CCS", "bodyText": "SI", "html": "<html></html>"}
            if "find((node)" in script and arg is None:
                return "https://www.chinesechemsoc.org/action/downloadSupplement?doi=10.31635%2Ftest&file=si.docx"
            return True

    class _FakeCCSCtx:
        class request:
            @staticmethod
            async def get(*a, **k):
                return type("R", (), {
                    "ok": True,
                    "headers": {"content-type": "text/html"},
                    "body": staticmethod(lambda: asyncio.sleep(0, result=b"<!DOCTYPE html><html>Just a moment</html>")),
                })()

    ccs_res = asyncio.run(
        atypon.try_ccs_si_asset(_FakeCCSPage(), _FakeCCSCtx(), "10.31635/test", tmp_path / "01_SI", timeout=100)
    )
    assert ccs_res["state"] != "downloaded"
    assert not (tmp_path / "01_SI.docx").exists()

    # Elsevier formatted PII, _page_matches_article, OJS &amp; unescape
    assert elsevier.extract_elsevier_pii_from_blob("https://linkinghub.elsevier.com/retrieve/pii/S2542-4351(20)30231-2") == "S2542435120302312"
    assert generic._page_matches_article("https://www.nature.com/articles/s41467-020-18964-x", "10.1038/s41467-020-18964-x", "nature") is True
    assert generic._page_matches_article("https://www.cell.com/action/showLogin", "10.1016/j.joule.2020.05.015", "elsevier") is False
    assert generic._page_matches_article("https://pubs.rsc.org/en/content/articlelanding/2020/ta/d0ta99999a", "10.1039/d4ta00001a", "rsc") is False
    assert ojs_cn.extract_ojs_cn_pdf_urls_from_html('<a href="/CN/attach_file.pdf?id=1&amp;type=main">PDF</a>', "https://j.cn/") == [
        "https://j.cn/CN/attach_file.pdf?id=1&type=main"
    ]


# ── GUI / HITL regression tests ───────────────────────────────────────────────


def test_gui_spa_regression_guards():
    from pathlib import Path

    html = Path("src/ref_downloader/gui/static/index.html").read_text(encoding="utf-8")
    # No duplicate Alpine x-init="init()", and connectSSE closes prior EventSource
    assert 'x-init="init()"' not in html
    assert "if (this._es)" in html and "this._es.close()" in html
    # Sync rows on run_started / startRun / retryWithCloak without race
    assert "_setRowsForRun" in html
    # Error banner rendered inside settings drawer + runDoctor handles errors
    drawer_idx = html.index('<aside class="drawer"')
    drawer_html = html[drawer_idx : html.index("</aside>", drawer_idx)]
    assert 'x-if="errorMessage"' in drawer_html
    assert 'if (!resp.ok)' in html[html.index("async runDoctor()") :]
    # markNoSi & saveSettings avoid clobbering Step 1 form
    assert "await this.loadConfig({ syncForm: false })" in html
    # FOUC x-cloak, step-btn nowrap, union selectAllPreview
    assert "[x-cloak] { display: none !important; }" in html
    assert 'x-show="showSettings" x-cloak class="drawer-backdrop"' in html
    assert "white-space: nowrap" in html
    assert "const merged = new Set(this.selectedPreviewIds);" in html


def test_hitl_stop_cancels_instead_of_retrying(tmp_path):
    import asyncio
    from ref_downloader.models import RunContext
    from ref_downloader.events import EventBus
    from ref_downloader.queues.manual import GUIInteractionChannel, ManualQueueManager

    async def _run():
        bus = EventBus()
        ch = GUIInteractionChannel(bus)

        async def _call_and_cancel(coro):
            task = asyncio.create_task(coro)
            await asyncio.sleep(0.01)
            ch.cancel_all("stop")
            return await task

        assert await _call_and_cancel(ch.prompt_manual_queue([{"id": 1, "label": "R1"}])) == "skip"
        assert await _call_and_cancel(ch.prompt_sso_login("elsevier", "https://example.com")) == "skip"
        assert await _call_and_cancel(ch.prompt_browser_ready("ready?")) is False

        # ManualQueueManager.flush must NOT invoke redownload_fn when stopped during prompt
        run_ctx = RunContext(project_dir=tmp_path)

        class _LivePage:
            def is_closed(self):
                return False

        run_ctx.manual_pages.append(
            {"id": 1, "label": "R1", "page": _LivePage(), "kind": "main_pdf", "url": "https://example.com"}
        )
        ref = {"id": 1, "label": "R1", "doi": "10.1000/stop", "publisher": "elsevier"}
        row = {"id": 1, "label": "R1", "doi": "10.1000/stop", "publisher": "elsevier", "pdf_status": "manual_pending"}

        retried = []

        async def _fake_redownload(*a, **k):
            retried.append(1)
            return {}

        mgr = ManualQueueManager(run_ctx, channel=ch)

        async def _trigger_stop():
            await asyncio.sleep(0.02)
            run_ctx.stop_requested = True
            ch.cancel_all("stop")

        stop_task = asyncio.create_task(_trigger_stop())
        await mgr.flush(
            ctx=object(),
            refs=[ref],
            report=[row],
            pdf_dest_fn=lambda r: tmp_path / f"{r['id']}.pdf",
            redownload_fn=_fake_redownload,
            merge_row_fn=lambda old, new: {**old, **new},
            upsert_row_fn=lambda rep, r: None,
            force=True,
        )
        await stop_task
        assert retried == []

    asyncio.run(_run())


def test_gui_api_validation_open_path_and_mark_no_si(tmp_path, monkeypatch):
    import json
    from fastapi.testclient import TestClient
    from ref_downloader.gui import routes as gui_routes
    from ref_downloader.gui.app import create_app
    from ref_downloader.state import RunStore

    cfg_path = tmp_path / "config.local.toml"
    app = create_app(config_path=cfg_path)
    mgr = app.state.session_manager

    # PUT /api/config rejects non-string path fields
    with TestClient(app) as client:
        r = client.put("/api/config", json={"zotero": {"db_path": 12345}})
        assert r.status_code == 400
        assert "zotero.db_path" in r.json()["detail"]

        r2 = client.put("/api/config", json={"browser": {"edge_profile_dir": ["bad"]}})
        assert r2.status_code == 400

        # Prepare proj1 with refs_validated.json + RunStore + report.md
        proj1 = tmp_path / "proj1"
        proj1.mkdir()
        refs = [
            {"id": 1, "label": "Author2020_Test", "doi": "10.1000/test-one", "publisher": "plos", "status": "verified"},
            {"id": 2, "label": "Author2021_Test", "doi": "10.1000/test-two", "publisher": "plos", "status": "verified"},
        ]
        (proj1 / "refs_validated.json").write_text(json.dumps({"references": refs}), encoding="utf-8")
        (proj1 / "report.md").write_text("# report", encoding="utf-8")

        store = RunStore(proj1)
        try:
            for ref in refs:
                store.upsert_ref_result(
                    {
                        "id": ref["id"],
                        "label": ref["label"],
                        "doi": ref["doi"],
                        "publisher": ref["publisher"],
                        "pdf_status": "downloaded",
                        "si_status": "not_attempted",
                    }
                )
            store.write_report_csv()
        finally:
            store.close()

        # POST /api/retry validates browser & layout enums
        r_bad_browser = client.post("/api/retry", json={"project_dir": str(proj1), "browser": "bogus"})
        assert r_bad_browser.status_code == 400
        r_bad_layout = client.post("/api/retry", json={"project_dir": str(proj1), "layout": "bogus"})
        assert r_bad_layout.status_code == 400

        # Run 1 with 2 refs -> Run 2 with 1 ref returns initial rows and clears stale row 1
        seen_events = []
        mgr.event_bus.add_listener(lambda e: seen_events.append(e))

        async def _fake_ctrl_run(self_ctrl):
            return {"rows": [dict(r, pdf_status="downloaded") for r in self_ctrl.all_refs if self_ctrl.run_config.matches_ref(r)]}

        from ref_downloader.pipeline.runner import RunController

        monkeypatch.setattr(RunController, "run", _fake_ctrl_run)
        r_run1 = client.post("/api/run", json={"project_dir": str(proj1), "ref_ids": [1, 2], "dry_run": True})
        assert r_run1.status_code == 200
        body1 = r_run1.json()
        assert [r["id"] for r in body1["rows"]] == [1, 2]
        # wait briefly for _runner task completion
        import time

        for _ in range(50):
            if not mgr.is_running():
                break
            time.sleep(0.01)

        r_run2 = client.post("/api/run", json={"project_dir": str(proj1), "ref_ids": [2], "dry_run": True})
        assert r_run2.status_code == 200
        body2 = r_run2.json()
        assert [r["id"] for r in body2["rows"]] == [2]
        run_started_events = [e for e in seen_events if e.get("action") == "run_started"]
        assert [r["id"] for r in run_started_events[-1]["rows"]] == [2]
        for _ in range(50):
            if not mgr.is_running():
                break
            time.sleep(0.01)

        # Previewing proj2 must NOT break /api/open-path on proj1
        from ref_downloader.gui import app as gui_app_mod
        import os as _os

        monkeypatch.setattr(
            gui_app_mod,
            "validate_references",
            lambda raw_data, **k: {
                "parent_doi": "",
                "parent_title": "",
                "summary": {},
                "references": [
                    {**r, "id": idx + 1, "label": r.get("label") or f"Ref{idx + 1}", "status": "verified"}
                    for idx, r in enumerate(raw_data.get("references", []))
                ],
            },
        )
        proj2 = tmp_path / "proj2"
        proj2.mkdir()
        (proj2 / "dois.txt").write_text("10.1000/test-one\n", encoding="utf-8")
        r_prev2 = client.post("/api/preview", json={"mode": "list", "input": str(proj2 / "dois.txt"), "output_dir": str(proj2)})
        assert r_prev2.status_code == 200

        opened = []
        monkeypatch.setattr(_os, "startfile", lambda p: opened.append(str(p)), raising=False)
        monkeypatch.setattr(gui_routes.subprocess, "Popen", lambda args: opened.append(args[-1]))
        r_open1 = client.post("/api/open-path", json={"path": str(proj1 / "report.md")})
        assert r_open1.status_code == 200
        assert opened and opened[-1].endswith("report.md")

        outside = tmp_path / "outside.txt"
        outside.write_text("secret", encoding="utf-8")
        r_open_out = client.post("/api/open-path", json={"path": str(outside)})
        assert r_open_out.status_code == 403

        # mark-no-si persists to RunStore so subsequent /api/export reflects verified_no_si
        r_mark = client.post("/api/mark-no-si/10.1000%2Ftest-one")
        assert r_mark.status_code == 200
        r_exp = client.post("/api/export", json={"project_dir": str(proj1), "formats": ["json"]})
        assert r_exp.status_code == 200
        manifest = json.loads((proj1 / "manifest.json").read_text(encoding="utf-8"))
        row1 = next(item for item in manifest["references"] if item["id"] == 1)
        assert row1["si_status"] == "not_applicable (verified_no_si)"


def test_desktop_pywebview_uses_filedialog_enum(monkeypatch):
    import sys
    import types
    from ref_downloader.gui.desktop import PyWebviewAPI

    captured = []

    class _FakeFileDialog:
        OPEN = "ENUM_OPEN"
        FOLDER = "ENUM_FOLDER"

    class _FakeWebview(types.ModuleType):
        FileDialog = _FakeFileDialog

        def __getattr__(self, name):
            if name in ("OPEN_DIALOG", "FOLDER_DIALOG"):
                raise AssertionError(f"Deprecated attribute {name} accessed!")
            raise AttributeError(name)

    class _FakeWin:
        def create_file_dialog(self, kind, **kwargs):
            captured.append(kind)
            return ["/tmp/chosen"]

    monkeypatch.setitem(sys.modules, "webview", _FakeWebview("webview"))
    api = PyWebviewAPI()
    api.attach_window(_FakeWin())
    assert api.pick_file("Select") == "/tmp/chosen"
    assert api.pick_folder("Select") == "/tmp/chosen"
    assert captured == ["ENUM_OPEN", "ENUM_FOLDER"]


# ── Publisher SI, hydration, routing, and barrier regression tests ────────────


def test_runner_skips_si_on_main_fail_and_isolates_si_playwright_error(tmp_path, monkeypatch):
    import asyncio
    from playwright.async_api import Error as PlaywrightError
    from ref_downloader.browser.capture import make_attempt
    from ref_downloader.models import RunConfig
    from ref_downloader.pipeline.runner import RunController
    from ref_downloader.state import STATUS_FAILED

    class _DummyPage:
        url = "https://doi.org/10.1063/5.0040021"

        async def close(self):
            pass

        def is_closed(self):
            return False

    class _DummyCtx:
        async def new_page(self):
            return _DummyPage()

    ref = {"id": 1, "label": "Grimme2021_TJOCP", "doi": "10.1063/5.0040021", "publisher": "aip", "status": "verified"}

    async def _run():
        # Case 1: Main PDF fails -> must return early with si_status="skipped (main_failed)" and NEVER enter SI
        proj_fail = tmp_path / "proj_fail"
        ctrl1 = RunController(proj_fail, [ref], run_config=RunConfig(download_si=True, auto_mode=True))
        si_called = []

        async def _fail_main(*a, **k):
            return make_attempt(STATUS_FAILED, "no_pdf_button_found")

        async def _should_not_run_si(*a, **k):
            si_called.append(True)
            return {}

        monkeypatch.setattr(ctrl1, "_dispatch_main_pdf", _fail_main)
        monkeypatch.setattr(ctrl1, "_download_si_for_ref", _should_not_run_si)
        row1 = await ctrl1.download_one(_DummyCtx(), ref, backend="edge")
        assert "failed" in row1["pdf_status"]
        assert row1["si_status"] == "skipped (main_failed)"
        assert si_called == []
        ctrl1.store.close()

        # Case 2: Main PDF already exists on disk (e.g. from OA fast lane) and SI raises PlaywrightError ->
        # must preserve main_path & pdf_status and isolate error to si_status!
        proj_oa = tmp_path / "proj_oa"
        (proj_oa / "main").mkdir(parents=True)
        existing_pdf = proj_oa / "main" / "01_Grimme2021_TJOCP.pdf"
        existing_pdf.write_bytes(b"%PDF-1.4\n" + b"x" * 6000)

        ctrl2 = RunController(proj_oa, [ref], run_config=RunConfig(download_si=True, auto_mode=True))

        async def _si_timeout(*a, **k):
            raise PlaywrightError("Page.goto: Timeout 15000ms exceeded")

        monkeypatch.setattr(ctrl2, "_download_si_for_ref", _si_timeout)
        row2 = await ctrl2.download_one(_DummyCtx(), ref, backend="edge")
        assert row2["pdf_status"] == "already_exists"
        assert row2["main_path"].endswith("01_Grimme2021_TJOCP.pdf")
        assert "failed (browser error:" in row2["si_status"]
        ctrl2.store.close()

    asyncio.run(_run())


def test_doi_landing_uses_15s_min_nav_timeout():
    import asyncio
    from ref_downloader.publishers import generic

    timeouts = []

    class _FakePage:
        url = "about:blank"

        async def goto(self, url, **kwargs):
            timeouts.append(kwargs.get("timeout"))
            self.url = "https://pubs.aip.org/aip/jcp/article/154/6/064103"

        async def wait_for_timeout(self, ms):
            pass

        async def title(self):
            return "Article"

        async def evaluate(self, script, *a):
            return {"title": "Article", "bodyText": "Full text", "html": "<html></html>"}

        def locator(self, *a):
            class _L:
                async def count(self):
                    return 0
            return _L()

    asyncio.run(generic.ensure_landing_page_for_si(_FakePage(), "10.1063/5.0040021", "aip"))
    assert timeouts and timeouts[0] >= 15_000


def test_mdpi_si_discovery_and_content_disposition_capture(tmp_path):
    import asyncio
    from ref_downloader.browser import capture
    from ref_downloader.publishers import generic, urls

    mdpi_si = "https://www.mdpi.com/article/10.3390/nano12152717/s1"
    html = f'<div class="supp"><a href="{mdpi_si}">Supplementary Materials</a></div>'
    extracted = generic.extract_si_links_from_html(html, "https://www.mdpi.com/2079-4991/12/15/2717", "mdpi")
    assert mdpi_si in extracted
    assert generic.is_probable_si_anchor(mdpi_si, "Supplementary Materials", "mdpi") is True
    assert generic.si_link_score(mdpi_si, "mdpi", "Supplementary Materials") >= 100

    assert urls.content_disposition_asset_ext("attachment; filename*=UTF-8''nanomaterials-12-02717-s001.zip") == ".zip"
    assert urls.content_disposition_asset_ext('attachment; filename="Table S1.xlsx"') == ".xlsx"
    assert urls.content_disposition_asset_ext("inline; filename=weird.exe") == ""

    # Live-equivalent MDPI /s1 response: 200 application/octet-stream + Content-Disposition *.zip + PK\x03\x04
    zip_bytes = b"PK\x03\x04" + b"\x00" * 1024

    class _FakeResp:
        ok = True
        status = 200
        headers = {
            "content-type": "application/octet-stream",
            "content-disposition": "attachment; filename*=UTF-8''nanomaterials-12-02717-s001.zip",
        }

        async def body(self):
            return zip_bytes

    class _FakeCtx:
        pages = []

        class request:
            @staticmethod
            async def get(*a, **k):
                return _FakeResp()

    class _FakePage:
        url = "https://www.mdpi.com/2079-4991/12/15/2717"

    dest = tmp_path / "01_Author2022_J.Nano_SI.pdf"
    res = asyncio.run(
        capture.try_direct_pdf(_FakePage(), _FakeCtx(), mdpi_si, dest, stage="si", allow_navigation=False)
    )
    assert res["state"] == "downloaded"
    assert res["asset_ext"] == ".zip"
    saved = Path(res["asset_path"])
    assert saved.name == "01_Author2022_J.Nano_SI.zip"
    assert saved.read_bytes() == zip_bytes

    # save_asset_download honors dl.suggested_filename when ext == ".bin" (dot-safe)
    src_tmp = tmp_path / "dl.tmp"
    src_tmp.write_bytes(zip_bytes)

    class _FakeDl:
        suggested_filename = "nanomaterials-12-02717-s001.zip"

        async def path(self):
            return str(src_tmp)

    dl_res = asyncio.run(
        capture.save_asset_download(_FakeDl(), tmp_path / "02_Foo.Bar_SI.bin", "si", ".bin")
    )
    assert dl_res["state"] == "downloaded"
    assert Path(dl_res["asset_path"]).name == "02_Foo.Bar_SI.zip"


def test_rsc_silverchair_selectors_and_hydration_poll(tmp_path, monkeypatch):
    import asyncio
    from ref_downloader.publishers import generic, urls

    assert 'a[href*="/article-pdf/"]' in urls.PDF_SELECTORS["rsc"]
    assert "a.article-pdfLink" in urls.PDF_SELECTORS["rsc"]

    # Simulate Silverchair RSC landing page where citation_pdf_url appears on 3rd poll
    polls = {"n": 0}
    target_pdf = "https://pubs.rsc.org/ee/article-pdf/3/1/43/12642247/b912904a.pdf"

    async def _fake_collect(page, pub, **k):
        polls["n"] += 1
        return [target_pdf] if polls["n"] >= 3 else []

    fetched = []

    async def _fake_direct(page, ctx, href, dest, **k):
        fetched.append(href)
        return {"state": "downloaded", "reason": "ctx_request_fetch", "size_kb": 957, "path": str(dest)}

    monkeypatch.setattr(generic, "collect_candidate_urls", _fake_collect)
    monkeypatch.setattr(generic, "try_direct_pdf", _fake_direct)

    class _FakePage:
        url = "https://pubs.rsc.org/ee/article/3/1/43/1234453/test"

        async def goto(self, *a, **k):
            pass

        async def wait_for_timeout(self, ms):
            pass

        def on(self, *a):
            pass

        def remove_listener(self, *a):
            pass

        async def title(self):
            return "Energy & Environmental Science"

        async def evaluate(self, *a):
            return {"title": "Article", "bodyText": "Abstract", "html": "<html></html>"}

        def locator(self, *a):
            class _L:
                async def count(self):
                    return 0
            return _L()

    class _FakeCtx:
        pages = []

    res = asyncio.run(
        generic.try_click_pdf(_FakePage(), _FakeCtx(), "10.1039/b912904a", "rsc", tmp_path / "01.pdf", use_current_page=True)
    )
    assert res["state"] == "downloaded"
    assert polls["n"] == 3
    assert fetched == [target_pdf]


def test_live_publisher_routing_jats_radware_aps_and_magtech(tmp_path):
    import asyncio
    from ref_downloader.browser import barriers
    from ref_downloader.config import Config
    from ref_downloader.models import RunContext
    from ref_downloader.network import should_bypass_proxy
    from ref_downloader.pipeline import validate
    from ref_downloader.publishers import elsevier, longtail, registry
    from ref_downloader.queues.auto_retry import AutoManualRetryManager, is_transient_auto_manual_reason

    # biomedcentral.com & mdpi-res.com bypass local proxy
    cfg = Config()
    assert should_bypass_proxy("https://jcheminf.biomedcentral.com/articles/10.1186/s13321-020-00472-1", cfg) is True
    assert should_bypass_proxy("https://pub.mdpi-res.com/nano/nano-12-02717/article_deploy/nano-12-02717-s001.zip", cfg) is True

    # Crossref HTML entities & JATS XML tags cleaned
    msg = {
        "title": ["Review—Electrochemical CO\n                    <sub>2</sub>\n                    Reduction &amp; SOF<sub>2</sub>sensing (Cu &lt; 5 wt%)"],
        "container-title": ["Energy &amp; Environmental Science"],
        "author": [{"family": "Smith", "given": "Jane"}],
        "issued": {"date-parts": [[2021]]},
    }
    norm = validate._normalize_crossref_msg(msg)
    assert norm["journal"] == "Energy & Environmental Science"
    assert norm["title"] == "Review—Electrochemical CO2 Reduction & SOF2sensing (Cu < 5 wt%)"
    assert "<sub" not in norm["title"] and "&amp;" not in norm["journal"]

    # radware_bot_manager not transient (max_attempts == 1)
    assert "radware_bot_manager" not in elsevier.ELSEVIER_TRANSIENT_POPUP_REASONS
    assert is_transient_auto_manual_reason("radware_bot_manager") is False
    retry_mgr = AutoManualRetryManager(RunContext(project_dir=tmp_path))
    assert retry_mgr.max_attempts_for_item({"reason": "radware_bot_manager", "publisher": "elsevier"}) == 1

    # APS does not unconditionally inject guessed /supplemental/ URLs
    assert longtail.longtail_extra_si_urls("10.1103/physrevb.104.l041103", "aps") == []

    # 10.3866 / 10.6023 Magtech DOIs not hijacked to elsevier by Crossref member_id="78"
    assert registry.detect_publisher("10.3866/EXAMPLE.20200001", "Acta Phys.-Chim. Sin.", member_id="78") == "magtech"
    assert registry.detect_publisher("10.6023/A18120512", "Acta Chim. Sinica", member_id="78") == "magtech"

    # Magtech /EN/human-captcha slider challenge detected by inspect_access_barrier
    class _FakeCaptchaPage:
        url = "https://journal.magtech.com.cn/EN/human-captcha"

        async def title(self):
            return "Journal Portal"

        async def evaluate(self, *a):
            return {
                "title": "Journal Portal",
                "bodyText": "Please verify first",
                "html": '<html><div id="mpanel1"></div><script src="/ajcaptcha/js/verify1.4.0.js"></script></html>',
            }

        def locator(self, *a):
            class _L:
                async def count(self):
                    return 0
            return _L()

    hit = asyncio.run(barriers.inspect_access_barrier(_FakeCaptchaPage(), "main_pdf"))
    assert hit is not None
    assert hit["kind"] == "captcha"
    assert hit["reason"] == "captcha_dom_detected"


def test_mdpi_si_rejects_external_citation_and_scholar_links():
    from ref_downloader.publishers import generic

    good_si = "https://www.mdpi.com/article/10.3390/nano12152717/s1"
    scholar_ref = "https://scholar.google.com/scholar_lookup?title=Test&doi=10.1134/S1087659618050176"
    doi_ref = "https://doi.org/10.1134/S1087659618050176"
    springer_ref = "https://link.springer.com/article/10.1134/S1087659618050176"

    assert generic.is_probable_si_anchor(good_si, "Supplementary Materials", "mdpi") is True
    assert generic.si_link_score(good_si, "mdpi", "Supplementary Materials") >= 100

    for bad in (scholar_ref, doi_ref, springer_ref):
        assert generic.is_probable_si_anchor(bad, "CrossRef", "mdpi") is False
        assert generic.si_link_score(bad, "mdpi", "CrossRef") <= 0

    html = (
        f'<a href="{good_si}">SI</a>'
        f'<a href="{scholar_ref}">Google Scholar</a>'
        f'<a href="{doi_ref}">CrossRef</a>'
    )
    assert generic.extract_si_links_from_html(html, "https://www.mdpi.com/2079-4991/12/15/2717", "mdpi") == [good_si]


# ── Cross-platform, packaging & standalone skill readiness tests ─────────────


def test_python_m_ref_downloader_entrypoint():
    import subprocess
    import sys

    proc = subprocess.run(
        [sys.executable, "-m", "ref_downloader", "--version"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0
    assert "0.5.0" in proc.stdout


def test_cli_headless_gui_missing_deps_returns_exit_2(monkeypatch, capsys):
    import importlib.util
    from ref_downloader import cli

    orig_find = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *a, **k: None if name in ("fastapi", "uvicorn") else orig_find(name, *a, **k),
    )
    rc = cli.main(["gui", "--headless-server", "--json"])
    assert rc == 2
    out = capsys.readouterr().out
    assert "fastapi" in out and "uvicorn" in out


def test_cli_doctor_neutral_text_and_macos_edge_detection(monkeypatch, capsys, tmp_path):
    import sys
    from ref_downloader import cli

    # macOS Edge bundle path check
    fake_mac_edge = tmp_path / "Microsoft Edge"
    fake_mac_edge.write_text("", encoding="utf-8")
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    orig_is_file = Path.is_file

    def _mac_is_file(self: Path) -> bool:
        if str(self).endswith("Microsoft Edge.app/Contents/MacOS/Microsoft Edge") or str(self).endswith(
            "Microsoft Edge.app\\Contents\\MacOS\\Microsoft Edge"
        ):
            return True
        return orig_is_file(self)

    monkeypatch.setattr(Path, "is_file", _mac_is_file)
    found = cli._find_edge_binary()
    assert found is not None and "Microsoft Edge.app" in found

    # Neutral doctor text on non-Windows without Clash
    monkeypatch.setattr(cli, "_check_tcp_port", lambda *a, **k: False)
    cfg_file = tmp_path / "clean.toml"
    cfg_file.write_text('[crossref]\nmailto = "clean@example.org"\n', encoding="utf-8")
    rc = cli.main(["doctor", "--offline", "--config", str(cfg_file)])
    assert rc == 0
    txt = capsys.readouterr().out
    assert "Proxy bypass:" in txt
    assert "clash_port_7897" not in txt
    assert "webview2=" not in txt
    monkeypatch.setattr(cli.sys, "platform", sys.platform)


def test_session_graceful_chromium_fallback_when_edge_missing(tmp_path):
    import asyncio
    from ref_downloader.browser.session import BrowserSessionManager

    calls: list[dict] = []

    class _FakeChromium:
        async def launch_persistent_context(self, user_data_dir, **kwargs):
            calls.append({"dir": user_data_dir, **kwargs})
            if kwargs.get("channel") == "msedge":
                raise RuntimeError("Executable doesn't exist at /opt/microsoft/msedge")
            return type("FakeCtx", (), {"pages": []})()

    class _FakePW:
        chromium = _FakeChromium()

    cfg = Config()
    cfg.browser.edge_profile_dir = str(tmp_path / "edge-profile")
    mgr = BrowserSessionManager(_FakePW(), cfg)
    ctx = asyncio.run(mgr.get_context("edge"))
    assert ctx is not None
    assert len(calls) == 2
    assert calls[0].get("channel") == "msedge"
    assert "channel" not in calls[1]


def test_zotero_file_localhost_uri_and_mailto_warning_path(tmp_path, capsys):
    from ref_downloader.config import warn_if_placeholder_mailto

    pdf = tmp_path / "sample.pdf"
    pdf.write_bytes(_pdf_bytes())
    uri = pdf.as_uri().replace("file:///", "file://localhost/", 1)
    assert dedup_mod._resolve_attachment_path(uri, "K1", None, None) == pdf

    warn_if_placeholder_mailto(Config())
    err = capsys.readouterr().err
    assert "config.local.toml" in err
