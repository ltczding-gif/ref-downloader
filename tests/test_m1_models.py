"""Offline tests for ref_downloader.models."""

from __future__ import annotations

import pytest

from ref_downloader.models import (
    PublisherBreaker,
    RefRecord,
    RunConfig,
    RunContext,
    build_output_stem,
    canonicalize_doi_input,
    doi_to_project_name,
    extract_year,
    looks_like_doi,
    make_label,
    normalize_doi,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("10.1021/jacs.5c05017", "10.1021/jacs.5c05017"),
        ("  https://doi.org/10.1038/s41586-024-00001-1.  ", "10.1038/s41586-024-00001-1"),
        ("http://dx.doi.org/10.1016/j.jpowsour.2020.228001;", "10.1016/j.jpowsour.2020.228001"),
        ("doi: 10.1002/adma.202100001", "10.1002/adma.202100001"),
        ("{<\"10.1039／c3ee41234a\">}", "10.1039/c3ee41234a"),
        ("doi：10．1103/PhysRevLett.120.010101,", "10.1103/PhysRevLett.120.010101"),
        ("https://doi.org/10.1021%2Fjacs.5c05017", "10.1021/jacs.5c05017"),
    ],
)
def test_canonicalize_doi_input_step0(raw: str, expected: str):
    assert canonicalize_doi_input(raw) == expected
    assert looks_like_doi(raw)
    assert normalize_doi(raw) == expected.lower()


@pytest.mark.parametrize("invalid", ["", "   ", "not a doi", "11.1000/abc", "/tmp/paper.pdf"])
def test_looks_like_doi_rejects_non_dois(invalid: str):
    assert not looks_like_doi(invalid)


def test_doi_to_project_name_sanitizes_illegal_windows_chars():
    assert doi_to_project_name("https://doi.org/10.1021/jacs.5c05017") == "jacs.5c05017"
    assert doi_to_project_name('10.99/a<b>c:d"e|f?g*h') == "a_b_c_d_e_f_g_h"
    assert doi_to_project_name("10.99/..") == "unnamed_project"


def test_build_output_stem_dynamic_zero_padding():
    assert build_output_stem(1, "Lee2020_JACS", max_id=9) == "01_Lee2020_JACS"
    assert build_output_stem(9, "Lee2020_JACS", max_id=99) == "09_Lee2020_JACS"
    assert build_output_stem(9, "Lee2020_JACS", max_id=100) == "009_Lee2020_JACS"
    assert build_output_stem(100, "Lee2020_JACS", max_id=120) == "100_Lee2020_JACS"


def test_ref_record_round_trip_preserves_full_authors_list():
    authors = [{"family": f"Author{i}", "given": f"G{i}"} for i in range(12)]
    rec = RefRecord(
        id=7,
        doi="10.1021/jacs.5c05017",
        status="verified",
        label="Author02025_JACS",
        title="Full Author Preservation",
        authors="Author0 et al.",
        authors_list=authors,
        year=2025,
        journal="Journal of the American Chemical Society",
        publisher="acs",
        member_id="316",
        volume="147",
        issue="1",
        pages="10-20",
        oa_pdf_url="https://example.org/paper.pdf",
        oa_source="unpaywall",
        oa_version="publishedVersion",
        pmcid="PMC1234567",
        crossref_tdm_urls=["https://example.org/tdm.pdf"],
    )
    restored = RefRecord.from_dict(rec.to_dict())
    assert restored == rec
    assert len(restored.authors_list) == 12


def test_run_config_matches_ref_filters():
    rc = RunConfig(only_ids={2, 3}, year_range=(2020, 2024), publishers={"ACS", "Nature"})
    assert rc.matches_ref({"id": 2, "year": 2022, "publisher": "acs"})
    assert not rc.matches_ref({"id": 1, "year": 2022, "publisher": "acs"})
    assert not rc.matches_ref({"id": 2, "year": 2019, "publisher": "acs"})
    assert not rc.matches_ref({"id": 2, "year": 2025, "publisher": "nature"})
    assert not rc.matches_ref({"id": 2, "year": 2022, "publisher": "wiley"})


def test_publisher_breaker_trips_and_recovers():
    ctx = RunContext()
    breaker = ctx.get_breaker("elsevier")
    assert isinstance(breaker, PublisherBreaker)
    assert not breaker.is_open(now=100.0)

    # First failure does not trip threshold=2
    assert breaker.record_failure("403", now=100.0) is False
    assert not breaker.is_open(now=100.0)

    # Second consecutive failure trips circuit open for 180s
    assert breaker.record_failure("cloudflare", now=105.0) is True
    assert breaker.is_open(now=110.0) is True
    assert breaker.remaining_cooldown(now=110.0) == pytest.approx(175.0)
    assert breaker.is_open(now=286.0) is False

    breaker.record_success()
    assert breaker.consecutive_failures == 0
    assert not breaker.is_open(now=110.0)


@pytest.mark.parametrize(
    ("meta", "expected_year"),
    [
        ({"published-print": {"date-parts": [[2021, 5, 1]]}}, 2021),
        ({"published-online": {"date-parts": [[2019]]}}, 2019),
        ({"publication_year": 2023}, 2023),
        ({"publicationYear": "2018"}, 2018),
        ({}, 0),
    ],
)
def test_extract_year_multi_registry(meta: dict, expected_year: int):
    assert extract_year(meta) == expected_year


def test_make_label_formats_clean_filename_token():
    assert make_label("Smith, John", 2024, "Nature Energy") == "Smith2024_NatEnergy"
    assert make_label("O'Connor", 2022, "Journal of the American Chemical Society") == "OConnor2022_JACS"
    assert make_label("", 2020, "") == "Unknown2020_Unknown"
