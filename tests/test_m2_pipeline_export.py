"""Offline tests for pipeline.{inputs,extract,validate,oa_fast_lane}, zotero.{dedup,rdf_export}, and export.*."""

from __future__ import annotations

import json
import sqlite3
import xml.etree.ElementTree as ET
import zipfile
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

import fitz
import pytest

from ref_downloader.config import Config
from ref_downloader.export.bib_ris import export_bibtex, export_ris
from ref_downloader.export.manifest import export_manifest_json
from ref_downloader.export.report import export_postmortem_md, export_report_md
from ref_downloader.pipeline import extract as extract_mod
from ref_downloader.pipeline import inputs as inputs_mod
from ref_downloader.pipeline import oa_fast_lane as oa_mod
from ref_downloader.pipeline import validate as validate_mod
from ref_downloader.state import RunStore
from ref_downloader.zotero.dedup import apply_zotero_dedup, index_zotero_pdfs, read_zotero_collection_items
from ref_downloader.zotero.rdf_export import export_zotero_rdf, guess_mime_type


# ── Shared offline mock helpers ──────────────────────────────────────────────

class _FakeResp:
    def __init__(self, status_code: int = 200, *, json_data: Any = None, text: str = "", content: bytes = b"") -> None:
        self.status_code = status_code
        self._json = json_data
        self.text = text
        self.content = content

    def json(self) -> Any:
        return self._json

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _make_article_pdf_bytes(
    *,
    title: str = "Electrochemical Reduction of CO2 on Copper",
    doi: str = "10.1021/jacs.5c05017",
    body_extra: str = "",
    pages: int = 2,
) -> bytes:
    """Create a realistic >5 KB PyMuPDF PDF with article metadata/sections."""
    doc = fitz.open()
    try:
        for i in range(pages):
            p = doc.new_page()
            if i == 0:
                p.insert_text(
                    (72, 72),
                    f"{title}\nDOI: {doi}\nAbstract\nIntroduction\n{body_extra}",
                )
            else:
                p.insert_text((72, 72), f"Results and References\n{body_extra}")
        raw = doc.tobytes(deflate=False)
        # Ensure >5000 bytes cleanly (PDF comments before %%EOF are valid and ignored by PyMuPDF)
        if len(raw) < 6000:
            pad = b"\n% " + (b"0123456789ABCDEF" * 400) + b"\n"
            raw = raw.replace(b"%%EOF", pad + b"%%EOF")
        return raw
    finally:
        doc.close()


def _create_mock_zotero_db(tmp_path: Path) -> tuple[Path, Path, dict[str, Path]]:
    """Build a minimal Zotero-schema SQLite DB + storage/ files for read-only tests."""
    zdir = tmp_path / "Zotero"
    storage = zdir / "storage"
    zdir.mkdir(parents=True, exist_ok=True)
    storage.mkdir(parents=True, exist_ok=True)
    db_path = zdir / "zotero.sqlite"

    att1_dir = storage / "KEYMAIN1"
    att1_dir.mkdir(parents=True, exist_ok=True)
    pdf1 = att1_dir / "paper1.pdf"
    pdf1.write_bytes(_make_article_pdf_bytes(doi="10.1021/jacs.5c05017"))

    att1_si_dir = storage / "KEYSI001"
    att1_si_dir.mkdir(parents=True, exist_ok=True)
    si1 = att1_si_dir / "paper1_SI.pdf"
    si1.write_bytes(_make_article_pdf_bytes(title="Supporting Information", doi="10.1021/jacs.5c05017"))

    att2_dir = storage / "KEYMAIN2"
    att2_dir.mkdir(parents=True, exist_ok=True)
    pdf2 = att2_dir / "paper2.pdf"
    pdf2.write_bytes(_make_article_pdf_bytes(title="Paper Two", doi="10.1038/s41586-024-00001-1"))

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

        INSERT INTO fields VALUES (1, 'DOI'), (2, 'title'), (3, 'publicationTitle'), (4, 'date');
        INSERT INTO items VALUES (10, 'PARENT01'), (11, 'KEYMAIN1'), (12, 'KEYSI001'), (20, 'PARENT02'), (21, 'KEYMAIN2');
        INSERT INTO itemDataValues VALUES
            (1, '10.1021/jacs.5c05017'),
            (2, 'CO2 Reduction Study'),
            (3, 'Journal of the American Chemical Society'),
            (4, '2025-01-15'),
            (5, '10.1038/s41586-024-00001-1'),
            (6, 'Nature Paper Two'),
            (7, 'Nature'),
            (8, '2024');
        INSERT INTO itemData VALUES
            (10, 1, 1), (10, 2, 2), (10, 3, 3), (10, 4, 4),
            (20, 1, 5), (20, 2, 6), (20, 3, 7), (20, 4, 8);
        INSERT INTO creators VALUES (1, 'Alice', 'Lee'), (2, 'Bob', 'Kim');
        INSERT INTO itemCreators VALUES (10, 1, 0), (20, 2, 0);
        INSERT INTO itemAttachments VALUES
            (11, 10, 'application/pdf', 'storage:paper1.pdf'),
            (12, 10, 'application/pdf', 'storage:paper1_SI.pdf'),
            (21, 20, 'application/pdf', 'storage:paper2.pdf');
        INSERT INTO collections VALUES (100, 'Electrochem Refs');
        INSERT INTO collectionItems VALUES (100, 10), (100, 20);
        """
    )
    conn.commit()
    conn.close()
    return db_path, storage, {"pdf1": pdf1, "si1": si1, "pdf2": pdf2}


# ── 1. pipeline/inputs.py ────────────────────────────────────────────────────

def test_inputs_step0_and_identifier_classification():
    d = inputs_mod.parse_identifier_token("  https://dx.doi.org/10.1021／jacs.5c05017.  ")
    assert d.kind == "doi" and d.doi == "10.1021/jacs.5c05017"

    ax = inputs_mod.parse_identifier_token("arXiv:2401.12345v2")
    assert ax.kind == "arxiv" and ax.doi == "10.48550/arxiv.2401.12345v2"

    pm = inputs_mod.parse_identifier_token("PMID: 38123456")
    assert pm.kind == "pmid" and pm.metadata["pmid"] == "38123456"

    s2 = inputs_mod.parse_identifier_token("corpusId:215416146")
    assert s2.kind == "s2" and s2.metadata["s2_id"] == "CorpusId:215416146"


def test_inputs_pmid_and_s2_mocked_resolution(monkeypatch):
    class _SyncClient:
        def __init__(self, url: str):
            self.url = url

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url: str):
            if "esummary.fcgi" in url:
                return _FakeResp(
                    200,
                    json_data={
                        "result": {
                            "38123456": {
                                "title": "PubMed Demo Title.",
                                "fulljournalname": "Nature Energy",
                                "pubdate": "2024 Feb",
                                "authors": [{"name": "Lee A"}],
                                "articleids": [{"idtype": "doi", "value": "10.1038/s41560-024-00001-1"}],
                            }
                        }
                    },
                )
            if "semanticscholar.org" in url:
                return _FakeResp(
                    200,
                    json_data={
                        "title": "S2 Demo Paper",
                        "year": 2023,
                        "venue": "ACS Catalysis",
                        "authors": [{"name": "Jane Doe"}],
                        "externalIds": {"DOI": "10.1021/acscatal.3c00001"},
                    },
                )
            return _FakeResp(404)

    monkeypatch.setattr(inputs_mod, "make_httpx_client", lambda url, cfg=None, **kw: _SyncClient(url))
    monkeypatch.setattr(inputs_mod, "_pace_s2", lambda *a, **kw: None)

    doi_pm, meta_pm = inputs_mod.resolve_pmid_to_doi("38123456")
    assert doi_pm == "10.1038/s41560-024-00001-1"
    assert meta_pm["year"] == 2024

    doi_s2, meta_s2 = inputs_mod.resolve_s2_to_doi("CorpusId:215416146")
    assert doi_s2 == "10.1021/acscatal.3c00001"
    assert meta_s2["journal"] == "ACS Catalysis"


def test_inputs_bib_ris_txt_csv_parsers(tmp_path):
    bib = tmp_path / "refs.bib"
    bib.write_text(
        "@article{Lee2024,\n"
        "  title = {CO2 Reduction},\n"
        "  author = {Lee, Alice},\n"
        "  journal = {JACS},\n"
        "  year = {2024},\n"
        "  doi = {https://doi.org/10.1021/jacs.5c05017}\n"
        "}\n"
        "@misc{Preprint2025,\n"
        "  title = {Preprint Work},\n"
        "  eprint = {2501.00001},\n"
        "  archivePrefix = {arXiv}\n"
        "}\n",
        encoding="utf-8",
    )
    bib_items = inputs_mod.parse_bibtex_file(bib)
    assert [it.doi for it in bib_items] == ["10.1021/jacs.5c05017", "10.48550/arxiv.2501.00001"]

    ris = tmp_path / "refs.ris"
    ris.write_text(
        "TY  - JOUR\nTI  - Battery Study\nAU  - Kim, Bob\nPY  - 2023\nJO  - Adv Mater\nDO  - 10.1002/adma.202300001\nER  - \n",
        encoding="utf-8",
    )
    ris_items = inputs_mod.parse_ris_file(ris)
    assert len(ris_items) == 1
    assert ris_items[0].doi == "10.1002/adma.202300001"
    assert ris_items[0].year == 2023

    csv_file = tmp_path / "batch.csv"
    csv_file.write_text("doi,title\n10.1038/s41586-024-00001-1,Nature Paper\n", encoding="utf-8")
    csv_items = inputs_mod.parse_text_or_csv_list(csv_file)
    assert len(csv_items) == 1 and csv_items[0].doi == "10.1038/s41586-024-00001-1"

    txt_file = tmp_path / "batch.txt"
    txt_file.write_text("# comment\n10.1016/j.jpowsour.2020.228001; arXiv:2401.12345\n", encoding="utf-8")
    txt_items = inputs_mod.parse_text_or_csv_list(txt_file)
    assert [it.doi for it in txt_items] == ["10.1016/j.jpowsour.2020.228001", "10.48550/arxiv.2401.12345"]


def test_inputs_zotero_collection_and_pdf_dir_scan(tmp_path):
    db_path, storage, _ = _create_mock_zotero_db(tmp_path)
    cfg = Config()
    cfg.zotero.db_path = str(db_path)
    cfg.zotero.storage_dir = str(storage)

    res_zot = inputs_mod.resolve_batch_inputs(zotero_collection="electrochem refs", resolve_network=False, cfg=cfg)
    assert res_zot["mode"] == "b"
    assert [it.doi for it in res_zot["items"]] == ["10.1021/jacs.5c05017", "10.1038/s41586-024-00001-1"]
    assert res_zot["refs_raw"]["total"] == 2

    pdf_dir = tmp_path / "pdfs"
    pdf_dir.mkdir()
    (pdf_dir / "a.pdf").write_bytes(_make_article_pdf_bytes(doi="10.1016/j.chempr.2024.01.001"))
    (pdf_dir / "empty_nodoi.pdf").write_bytes(_make_article_pdf_bytes(doi="no-doi-here"))

    res_pdf = inputs_mod.resolve_batch_inputs(pdf_dir=pdf_dir, resolve_network=False, cfg=cfg)
    assert res_pdf["mode"] == "b"
    assert res_pdf["refs_raw"]["total"] == 1
    assert res_pdf["refs_raw"]["references"][0]["doi"] == "10.1016/j.chempr.2024.01.001"


# ── 2. pipeline/extract.py ───────────────────────────────────────────────────

def test_extract_cascade_crossref_openalex_s2_opencitations_and_dedupe(monkeypatch):
    class _Client:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url: str):
            if "api.crossref.org/works/10.1021" in url:
                # 1/6 refs has DOI (< 50% even after OpenAlex & S2 -> triggers all 4 sources)
                return _FakeResp(
                    200,
                    json_data={
                        "message": {
                            "title": ["Parent Paper Title"],
                            "reference": [
                                {"DOI": "10.1021/ref1", "key": "r1"},
                                {"unstructured": "Unstructured ref without doi 1"},
                                {"unstructured": "Unstructured ref without doi 2"},
                                {"unstructured": "Unstructured ref without doi 3"},
                                {"unstructured": "Unstructured ref without doi 4"},
                                {"unstructured": "Unstructured ref without doi 5"},
                            ],
                        }
                    },
                )
            if "api.openalex.org/works/https://doi.org/" in url:
                return _FakeResp(
                    200,
                    json_data={
                        "title": "Parent Paper Title",
                        "referenced_works": ["https://openalex.org/W1", "https://openalex.org/W2"],
                    },
                )
            if "filter=openalex_id:" in url:
                return _FakeResp(
                    200,
                    json_data={
                        "results": [
                            {"id": "https://openalex.org/W1", "doi": "https://doi.org/10.1021/ref1", "title": "Ref 1", "publication_year": 2020},
                            {"id": "https://openalex.org/W2", "doi": "https://doi.org/10.1038/ref2", "title": "Ref 2", "publication_year": 2021},
                        ]
                    },
                )
            if "semanticscholar.org" in url:
                return _FakeResp(
                    200,
                    json_data={
                        "data": [
                            {"citedPaper": {"paperId": "p3", "title": "Ref 3", "year": 2022, "externalIds": {"ArXiv": "2201.00001"}}},
                        ]
                    },
                )
            if "opencitations.net" in url:
                return _FakeResp(
                    200,
                    json_data=[{"oci": "oci1", "cited": "doi:10.1002/ref4", "creation": "2023-01"}],
                )
            return _FakeResp(404)

    monkeypatch.setattr(extract_mod, "make_httpx_client", lambda url, cfg=None, **kw: _Client())
    monkeypatch.setattr(extract_mod, "_pace_s2", lambda *a, **kw: None)

    out = extract_mod.extract_references("10.1021/parent", resolve_unstructured=False)
    dois = [r["doi"] for r in out["references"] if r["doi"]]
    assert "10.1021/ref1" in dois
    assert "10.1038/ref2" in dois
    assert "10.48550/arxiv.2201.00001" in dois
    assert "10.1002/ref4" in dois
    # 10.1021/ref1 was present in both Crossref & OpenAlex -> deduplicated
    assert dois.count("10.1021/ref1") == 1
    assert set(out["sources"]) == {"crossref", "openalex", "semanticscholar", "opencitations"}


def test_extract_unstructured_verification_gate_and_pdf_grobid_fallback(monkeypatch, tmp_path):
    class _VerifyClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url: str):
            if "query.bibliographic=" in url:
                return _FakeResp(
                    200,
                    json_data={
                        "message": {
                            "items": [
                                {
                                    "DOI": "10.1021/wrong2010",
                                    "author": [{"family": "WrongAuthor"}],
                                    "published-print": {"date-parts": [[2010]]},
                                    "title": ["Totally Unrelated Title"],
                                },
                                {
                                    "DOI": "10.1021/matched2021",
                                    "author": [{"family": "Smith"}],
                                    "published-print": {"date-parts": [[2021]]},
                                    "volume": "143",
                                    "page": "1234-1240",
                                    "title": ["Copper Catalysis in CO2 Electroreduction"],
                                },
                            ]
                        }
                    },
                )
            if "/api/isalive" in url:
                return _FakeResp(200, text="true")
            return _FakeResp(404)

        def post(self, url: str, files=None):
            if "/api/processReferences" in url:
                tei = (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<TEI xmlns="http://www.tei-c.org/ns/1.0"><text><body><listBibl>'
                    '<biblStruct xml:id="b0"><analytic><title>Grobid Ref Title</title>'
                    '<author><persName><surname>Chen</surname></persName></author></analytic>'
                    '<monogr><title>Nature</title><imprint><date when="2022"/>'
                    '<biblScope unit="volume">600</biblScope><biblScope unit="page" from="10"/>'
                    '</imprint></monogr><idno type="DOI">10.1038/grobid-001</idno></biblStruct>'
                    '</listBibl></body></text></TEI>'
                )
                return _FakeResp(200, text=tei)
            return _FakeResp(404)

    monkeypatch.setattr(extract_mod, "make_httpx_client", lambda url, cfg=None, **kw: _VerifyClient())

    # Unstructured verification picks Smith 2021 and rejects WrongAuthor 2010
    doi = extract_mod.resolve_unstructured_reference(
        {"author": "Smith, J.", "year": "2021", "volume": "143", "first_page": "1234", "title": "Copper Catalysis CO2 Electroreduction"}
    )
    assert doi == "10.1021/matched2021"

    # Local PDF fitz fallback when APIs return 0 refs
    pdf = tmp_path / "parent.pdf"
    pdf.write_bytes(
        _make_article_pdf_bytes(
            body_extra="References\n[1] Doe, J. 2020, 10.1016/j.joule.2020.01.002\n[2] arXiv:2305.00001",
            pages=1,
        )
    )
    pdf_refs = extract_mod.extract_refs_from_pdf(pdf, resolve_unstructured=False)
    pdf_dois = {r["doi"] for r in pdf_refs}
    assert "10.1016/j.joule.2020.01.002" in pdf_dois
    assert "10.48550/arxiv.2305.00001" in pdf_dois

    # Optional GROBID hook via extract_references when APIs fail
    out_grobid = extract_mod.extract_references(
        "10.99999/missing-parent",
        pdf_path=pdf,
        grobid_url="http://localhost:8070",
        resolve_unstructured=False,
    )
    assert out_grobid["sources"] == ["grobid"]
    assert out_grobid["references"][0]["doi"] == "10.1038/grobid-001"


# ── 3. pipeline/validate.py ──────────────────────────────────────────────────

def test_validate_multi_registry_and_full_authors_preserved(monkeypatch):
    eight_authors = [{"family": f"Fam{i}", "given": f"Giv{i}"} for i in range(8)]

    class _ValClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url: str):
            # 10.1021 -> Crossref with 8 authors + TDM link
            if "api.crossref.org/works/10.1021" in url:
                return _FakeResp(
                    200,
                    json_data={
                        "message": {
                            "title": ["Eight Author Paper"],
                            "container-title": ["Journal of the American Chemical Society"],
                            "author": eight_authors,
                            "published-print": {"date-parts": [[2024]]},
                            "member": "316",
                            "volume": "146",
                            "page": "100-110",
                            "link": [{"URL": "https://pubs.acs.org/doi/pdf/10.1021/test", "content-type": "application/pdf"}],
                        }
                    },
                )
            # 10.5281 -> DataCite fallback (Crossref & OpenAlex miss)
            if "api.datacite.org/dois/10.5281" in url:
                return _FakeResp(
                    200,
                    json_data={
                        "data": {
                            "attributes": {
                                "titles": [{"title": "Zenodo Dataset"}],
                                "creators": [{"familyName": "Muller", "givenName": "Hans"}],
                                "publicationYear": 2023,
                                "publisher": "Zenodo",
                            }
                        }
                    },
                )
            # 10.1360 -> doi.org CSL-JSON fallback
            if "doi.org/10.1360" in url:
                return _FakeResp(
                    200,
                    json_data={
                        "DOI": "10.1360/tb-2023-0001",
                        "title": "Chinese Science Bulletin Paper",
                        "container-title": "Science China Chemistry",
                        "author": [{"family": "Zhang", "given": "Wei"}],
                        "issued": {"date-parts": [[2023]]},
                    },
                )
            return _FakeResp(404)

    monkeypatch.setattr(validate_mod, "make_httpx_client", lambda url, cfg=None, **kw: _ValClient())

    raw_data = {
        "parent_doi": "10.1021/parent",
        "references": [
            {"id": 1, "doi": "10.1021/test"},
            {"id": 2, "doi": "10.5281/zenodo.123456"},
            {"id": 3, "doi": "10.1360/tb-2023-0001"},
            {"id": 4, "doi": None, "unstructured": "Personal communication"},
        ],
    }
    validated = validate_mod.validate_references(raw_data, enrich_oa=False, rate_limit_delay=0.0)
    assert validated["summary"] == {"total": 4, "verified": 3, "failed": 0, "no_doi": 1}

    by_id = {r["id"]: r for r in validated["references"]}
    assert len(by_id[1]["authors_list"]) == 8  # No 5-author truncation!
    assert by_id[1]["publisher"] == "acs"
    assert by_id[1]["crossref_tdm_urls"] == ["https://pubs.acs.org/doi/pdf/10.1021/test"]
    assert by_id[2]["publisher"] == "zenodo"
    assert by_id[2]["year"] == 2023
    assert by_id[3]["publisher"] == "sciengine"
    assert by_id[4]["status"] == "no_doi"


# ── 4. pipeline/oa_fast_lane.py ──────────────────────────────────────────────

def test_oa_fast_lane_tier0_and_enrichment_tiers_and_pdf_verification(monkeypatch, tmp_path):
    # Tier 0 deterministic URLs
    t0_arxiv = oa_mod.deterministic_oa_urls({"doi": "10.48550/arXiv.2401.00001"})
    assert t0_arxiv[0][0] == "https://arxiv.org/pdf/2401.00001.pdf"
    t0_mdpi = oa_mod.deterministic_oa_urls({"doi": "10.3390/catal14010001"})
    assert t0_mdpi[0][0] == "https://www.mdpi.com/10.3390/catal14010001/pdf"
    t0_natcomm = oa_mod.deterministic_oa_urls({"doi": "10.1038/s41467-024-00001-1", "journal": "Nature Communications"})
    assert t0_natcomm[0][0] == "https://www.nature.com/articles/s41467-024-00001-1.pdf"
    # ChemRxiv 10.26434 must NOT emit an HTML article-details page in Tier 0
    t0_chemrxiv = oa_mod.deterministic_oa_urls({"doi": "10.26434/chemrxiv.15000484/v1", "publisher": "chemrxiv"})
    assert all("article-details" not in u for u, _, _ in t0_chemrxiv)

    good_pdf = _make_article_pdf_bytes(title="Valid OA Paper", doi="10.48550/arxiv.2401.00001")
    mismatch_pdf = _make_article_pdf_bytes(
        title="Quantum Gravity Spacetime Manifold",
        doi="10.9999/other-paper",
        body_extra="Topology geometry tensor calculus",
    )

    # Build a PMC SI zip archive containing a valid SI PDF and a duplicate of main PDF
    si_pdf = _make_article_pdf_bytes(title="Supporting Information for Study", doi="10.1038/unpaywall-1")
    unpaywall_main_pdf = _make_article_pdf_bytes(title="Unpaywall Published Study", doi="10.1038/unpaywall-1")
    arch_path = tmp_path / "pmc_test.zip"
    with zipfile.ZipFile(arch_path, "w") as zf:
        zf.writestr("supp_dup.pdf", unpaywall_main_pdf)
        zf.writestr("supp_info.pdf", si_pdf)
    arch_bytes = arch_path.read_bytes()

    class _SyncOAClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url: str):
            if "api.openalex.org/works?filter=doi:" in url:
                return _FakeResp(
                    200,
                    json_data={
                        "results": [
                            {
                                "doi": "https://doi.org/10.1016/oa-alex",
                                "best_oa_location": {"pdf_url": "https://repo.example.org/oa-alex.pdf", "version": "acceptedVersion"},
                                "ids": {"pmcid": "PMC999999"},
                            }
                        ]
                    },
                )
            if "api.unpaywall.org/v2/" in url and "unpaywall-1" in url:
                return _FakeResp(
                    200,
                    json_data={
                        "oa_locations": [
                            {"url_for_pdf": "https://repo.example.org/accepted.pdf", "version": "acceptedVersion"},
                            {"url_for_pdf": "https://pub.example.org/published.pdf", "version": "publishedVersion"},
                        ]
                    },
                )
            return _FakeResp(404)

        def post(self, url: str, json=None):
            if "semanticscholar.org/graph/v1/paper/batch" in url:
                return _FakeResp(200, json_data=[{"openAccessPdf": {"url": "https://s2.example.org/s2.pdf"}}])
            return _FakeResp(404)

    @asynccontextmanager
    async def _async_oa_client(url: str, cfg=None, **kw):
        class _AsyncC:
            async def get(self, u: str):
                if "arxiv.org/pdf/2401.00001.pdf" in u:
                    return _FakeResp(200, content=good_pdf)
                if "pub.example.org/published.pdf" in u:
                    return _FakeResp(200, content=unpaywall_main_pdf)
                if "oa/oa.fcgi" in u:
                    return _FakeResp(
                        200,
                        text='<OA><records><record><link format="zip" href="https://pmc.example.org/supp.zip"/></record></records></OA>',
                    )
                if "pmc.example.org/supp.zip" in u:
                    return _FakeResp(200, content=arch_bytes)
                if "repo.example.org/oa-alex.pdf" in u:
                    # Wrong preprint/cover-page mismatch -> must be rejected!
                    return _FakeResp(200, content=mismatch_pdf)
                return _FakeResp(404)

        yield _AsyncC()

    monkeypatch.setattr(oa_mod, "make_httpx_client", lambda url, cfg=None, **kw: _SyncOAClient())
    monkeypatch.setattr(oa_mod, "make_async_httpx_client", _async_oa_client)

    refs = [
        {"id": 1, "doi": "10.48550/arxiv.2401.00001", "label": "Arxiv2024", "title": "Valid OA Paper", "status": "verified"},
        {"id": 2, "doi": "10.1038/unpaywall-1", "label": "Unpay2024", "title": "Unpaywall Published Study", "pmcid": "PMC12345", "status": "verified"},
        {"id": 3, "doi": "10.1016/oa-alex", "label": "Mismatch2024", "title": "Expected Electrochemistry Paper", "status": "verified"},
    ]

    import asyncio

    proj_dir = tmp_path / "oa_proj"
    store = RunStore(proj_dir)
    try:
        summary = asyncio.run(oa_mod.run_oa_fast_lane(refs, proj_dir, store=store))
    finally:
        store.close()

    assert [r["id"] for r in summary["downloaded"]] == [1, 2]
    assert [r["id"] for r in summary["remaining"]] == [3]  # Mismatched PDF rejected cleanly!
    # Unpaywall preferred publishedVersion over acceptedVersion
    assert refs[1]["oa_source"] == "tier2:unpaywall"
    assert refs[1]["oa_version"] == "publishedVersion"
    assert (proj_dir / "main" / "01_Arxiv2024.pdf").is_file()
    assert (proj_dir / "main" / "02_Unpay2024.pdf").is_file()
    assert (proj_dir / "si" / "02_Unpay2024_SI.pdf").is_file()
    assert not (proj_dir / "main" / "03_Mismatch2024.pdf").exists()
    assert not (proj_dir / "main" / "03_Mismatch2024.pdf.part").exists()


# ── 5. zotero/dedup.py & zotero/rdf_export.py ────────────────────────────────

def test_zotero_dedup_modes_and_rdf_export(tmp_path):
    db_path, storage, files = _create_mock_zotero_db(tmp_path)
    idx = index_zotero_pdfs(db_path, storage)
    assert "10.1021/jacs.5c05017" in idx
    assert len(idx["10.1021/jacs.5c05017"]) == 2

    items = read_zotero_collection_items(db_path, storage, "Electrochem Refs")
    assert len(items) == 2

    refs = [
        {
            "id": 1,
            "doi": "10.1021/jacs.5c05017",
            "label": "Lee2025_JACS",
            "title": "CO2 Reduction Study",
            "journal": "JACS",
            "year": 2025,
            "authors": "Lee Alice, Kim Bob",
            "authors_list": [{"family": "Fam", "given": f"G{i}"} for i in range(6)],
            "volume": "147",
            "pages": "1-10",
            "publisher": "acs",
        },
        {
            "id": 2,
            "doi": "10.1038/s41586-024-00001-1",
            "label": "Kim2024_Nature",
            "title": "Nature Paper Two",
            "journal": "Nature",
            "year": 2024,
            "publisher": "nature",
        },
        {
            "id": 3,
            "doi": "10.1002/missing",
            "label": "New2024_Wiley",
            "title": "Not in Zotero",
            "journal": "Adv Mater",
            "year": 2024,
            "publisher": "wiley",
        },
    ]

    proj_copy = tmp_path / "proj_copy"
    res_copy = apply_zotero_dedup(refs, proj_copy, mode="copy", db_path=db_path, storage_dir=storage)
    assert res_copy["matched_count"] == 2
    assert res_copy["decisions"][1]["skip_main"] is True
    assert res_copy["decisions"][1]["skip_si"] is False
    assert res_copy["decisions"][3]["matched"] is False
    assert (proj_copy / "main" / "01_Lee2025_JACS.pdf").is_file()

    # Check si-only vs skip modes
    res_skip = apply_zotero_dedup(refs, tmp_path / "proj_skip", mode="skip", db_path=db_path, storage_dir=storage)
    assert res_skip["decisions"][1]["skip_si"] is True  # has_si_attached=True in mock Zotero
    assert res_skip["decisions"][2]["skip_si"] is False

    res_si_only = apply_zotero_dedup(refs, tmp_path / "proj_sionly", mode="si-only", db_path=db_path, storage_dir=storage)
    assert res_si_only["decisions"][1]["skip_main"] is True
    assert res_si_only["decisions"][1]["skip_si"] is False

    # Add multi-SI files (.pdf + .xlsx) for ref 1 in proj_copy and export zotero_import.rdf
    (proj_copy / "si").mkdir(parents=True, exist_ok=True)
    si_pdf = proj_copy / "si" / "01_Lee2025_JACS_SI.pdf"
    si_xlsx = proj_copy / "si" / "01_Lee2025_JACS_SI_2.xlsx"
    si_pdf.write_bytes(_make_article_pdf_bytes(title="SI 1"))
    si_xlsx.write_bytes(b"PK\x03\x04xlsx")

    store_rows = [
        {
            "id": 1,
            "main_path": "main/01_Lee2025_JACS.pdf",
            "si_paths": ["si/01_Lee2025_JACS_SI.pdf", "si/01_Lee2025_JACS_SI_2.xlsx"],
            "pdf_status": "downloaded (10 KB)",
            "si_status": "downloaded (2 files)",
        }
    ]
    rdf_path = export_zotero_rdf(refs, store_rows, proj_copy)
    assert rdf_path == proj_copy / "zotero_import.rdf"
    tree = ET.parse(rdf_path)
    root = tree.getroot()

    ns = {
        "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
        "bib": "http://purl.org/net/biblio#",
        "zotero": "http://www.zotero.org/namespaces/export#",
        "link": "http://purl.org/rss/1.0/modules/link/",
        "foaf": "http://xmlns.com/foaf/0.1/",
    }
    articles = root.findall("bib:Article", ns)
    assert len(articles) == 3
    # Full 6 authors exported (no 5-author cap)
    assert len(articles[0].findall(".//foaf:Person", ns)) == 6
    attachments = root.findall("zotero:Attachment", ns)
    assert len(attachments) == 4  # ref1: main + 2 SI, ref2: main
    rel_resources = [el.attrib[f"{{{ns['rdf']}}}resource"] for el in root.findall(".//zotero:Attachment/rdf:resource", ns)]
    assert "main/01_Lee2025_JACS.pdf" in rel_resources
    assert "si/01_Lee2025_JACS_SI.pdf" in rel_resources
    assert "si/01_Lee2025_JACS_SI_2.xlsx" in rel_resources
    mimes = [el.text for el in root.findall(".//zotero:Attachment/link:type", ns)]
    assert "application/pdf" in mimes
    assert guess_mime_type(si_xlsx) in mimes


# ── 6. export/{bib_ris,manifest,report}.py ───────────────────────────────────

def test_exporters_deterministic_sort_and_content(tmp_path):
    proj_dir = tmp_path / "export_proj"
    (proj_dir / "main").mkdir(parents=True, exist_ok=True)
    (proj_dir / "main" / "02_Beta2023_Nature.pdf").write_bytes(b"%PDF-1.4")

    # Pass refs out of ID order (10, 2, 1)
    refs = [
        {"id": 10, "doi": "10.1002/ten", "label": "Gamma2024_AdvMater", "title": "Paper Ten", "authors_list": [{"family": "Gamma", "given": "C"}], "year": 2024, "journal": "Adv Mater", "publisher": "wiley"},
        {"id": 2, "doi": "10.1038/two", "label": "Beta2023_Nature", "title": "Paper Two", "authors_list": [{"family": "Beta", "given": "B"}], "year": 2023, "journal": "Nature", "publisher": "nature"},
        {"id": 1, "doi": "10.1021/one", "label": "Alpha2022_JACS", "title": "Paper One", "authors_list": [{"family": "Alpha", "given": "A"}], "year": 2022, "journal": "JACS", "publisher": "acs"},
    ]
    store_rows = [
        {"id": 10, "label": "Gamma2024_AdvMater", "pdf_status": "manual_pending (403)", "si_status": "", "main_path": "", "si_paths": "[]", "retry_count": 2, "ref_duration_s": "12.5"},
        {"id": 2, "label": "Beta2023_Nature", "pdf_status": "downloaded (50 KB)", "si_status": "downloaded (20 KB)", "main_path": "main/02_Beta2023_Nature.pdf", "si_paths": '["si/02_Beta2023_Nature_SI.pdf"]', "oa_source": "tier0:gold_oa", "ref_duration_s": "1.2"},
        {"id": 1, "label": "Alpha2022_JACS", "pdf_status": "failed_auto (timeout)", "si_status": "", "main_path": "", "si_paths": "[]", "ref_duration_s": "30.0"},
    ]

    bib_p = export_bibtex(refs, store_rows, proj_dir)
    ris_p = export_ris(refs, store_rows, proj_dir)
    man_p = export_manifest_json(refs, store_rows, proj_dir, parent_doi="10.1021/parent")
    rep_p = export_report_md(refs, store_rows, proj_dir, parent_doi="10.1021/parent")
    pm_p = export_postmortem_md(proj_dir, report_rows=store_rows)

    bib_text = bib_p.read_text(encoding="utf-8")
    assert bib_text.index("Alpha2022_JACS") < bib_text.index("Beta2023_Nature") < bib_text.index("Gamma2024_AdvMater")
    assert ":main/02_Beta2023_Nature.pdf:application/pdf" in bib_text

    ris_text = ris_p.read_text(encoding="utf-8")
    assert ris_text.index("ID  - 1") < ris_text.index("ID  - 2") < ris_text.index("ID  - 10")
    assert "L1  - si/02_Beta2023_Nature_SI.pdf" in ris_text

    manifest = json.loads(man_p.read_text(encoding="utf-8"))
    assert [r["id"] for r in manifest["references"]] == [1, 2, 10]
    assert manifest["summary"]["total"] == 3

    rep_text = rep_p.read_text(encoding="utf-8")
    assert "[10.1021/one](https://doi.org/10.1021/one)" in rep_text
    assert "| 1 |" in rep_text and "| 2 |" in rep_text and "| 10 |" in rep_text

    pm_text = pm_p.read_text(encoding="utf-8")
    assert "## Grouped Issues" in pm_text
    assert "timeout" in pm_text
    assert "## Manual Pending" in pm_text
    assert "## Slowest Refs" in pm_text
