"""Offline tests for EventBus (events.py) and RunStore/state (state.py)."""

from __future__ import annotations

import asyncio
import csv
import json
import sqlite3
from pathlib import Path

import pytest

from ref_downloader.events import EventBus, load_events_by_ref
from ref_downloader.models import current_ref
from ref_downloader.state import (
    REPORT_FIELDNAMES,
    RunStore,
    atomic_write_bytes,
    cleanup_part_file,
    finalize_part_file,
    find_existing_main_pdf,
    find_existing_si_assets,
    part_path_for,
    ref_output_paths,
)


def test_event_bus_jsonl_listeners_and_load_by_ref(tmp_path):
    events_path = tmp_path / "runs" / "events.jsonl"
    bus = EventBus(events_path=events_path)
    received: list[dict] = []
    bus.add_listener(received.append)

    token = current_ref.set({"id": 3, "label": "Lee2024_JACS", "doi": "10.1021/test", "publisher": "acs"})
    try:
        bus.emit("download", "pdf_fetch", "ok", url="https://pubs.acs.org/1", detail="saved")
        bus.emit("download", "si_fetch", "skip", ref={"id": 5, "label": "Kim2023_Nature", "doi": "10.1038/x", "publisher": "nature"})
    finally:
        current_ref.reset(token)

    assert bus.flush(timeout=2.0) is True
    bus.close(timeout=2.0)

    assert len(received) == 2
    grouped = load_events_by_ref(events_path)
    assert set(grouped.keys()) == {3, 5}
    assert grouped[3][0]["label"] == "Lee2024_JACS"
    assert grouped[5][0]["publisher"] == "nature"


def test_event_bus_async_sse_fanout(tmp_path):
    events_path = tmp_path / "events.jsonl"
    bus = EventBus(events_path=events_path)

    async def _run():
        q = bus.subscribe()
        bus.emit("oa_fast_lane", "tier0", "downloaded", detail="arxiv")
        bus.emit("download", "progress", "ok")
        ev1 = await asyncio.wait_for(q.get(), timeout=1.0)
        ev2 = await asyncio.wait_for(q.get(), timeout=1.0)
        bus.unsubscribe(q)
        return ev1, ev2

    ev1, ev2 = asyncio.run(_run())
    bus.close()
    assert ev1["stage"] == "oa_fast_lane"
    assert ev2["action"] == "progress"


def test_part_staging_atomic_promote_and_cleanup(tmp_path):
    dest = tmp_path / "main" / "01_Test2024_JACS.pdf"
    part = part_path_for(dest)
    assert part.name == "01_Test2024_JACS.pdf.part"

    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b"%PDF-1.4 sample")
    finalize_part_file(part, dest)
    assert dest.exists()
    assert not part.exists()

    # Cleanup removes .part cleanly
    atomic_write_bytes(dest, b"%PDF-1.4 replaced")
    assert dest.read_bytes() == b"%PDF-1.4 replaced"
    part.write_bytes(b"stale")
    cleanup_part_file(dest)
    assert not part.exists()


def test_run_store_sqlite_wal_and_deterministic_csv(tmp_path):
    project_dir = tmp_path / "proj"
    store = RunStore(project_dir)
    try:
        mode = store._conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"

        store.start_run("run-001", total_refs=3, layout="split-si")
        # Insert out of ref_id order (10, 2, 1) to verify deterministic sorting
        store.upsert_ref_result(
            {"id": 10, "label": "Z2024_ACS", "doi": "10.1021/10", "publisher": "acs", "pdf_status": "downloaded (100 KB)", "si_paths": ["si/010_Z2024_ACS_SI.pdf"]}
        )
        store.upsert_ref_result(
            {"id": 2, "label": "B2023_Nature", "doi": "10.1038/2", "publisher": "nature", "pdf_status": "downloaded (200 KB)"}
        )
        store.upsert_ref_result(
            {"id": 1, "label": "A2022_Wiley", "doi": "10.1002/1", "publisher": "wiley", "pdf_status": "failed_auto"}
        )
        store.finish_run("run-001", status="completed")

        run_dir = project_dir / "runs" / "run-001"
        csv_path = store.write_report_csv(run_dir=run_dir)
    finally:
        store.close()

    assert csv_path.exists()
    assert (run_dir / "download_report.csv").exists()
    with open(csv_path, "r", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    assert [int(r["id"]) for r in rows] == [1, 2, 10]
    assert list(rows[0].keys())[: len(REPORT_FIELDNAMES)] == REPORT_FIELDNAMES
    assert json.loads(rows[2]["si_paths"]) == ["si/010_Z2024_ACS_SI.pdf"]


def test_output_layouts_and_legacy_zero_pad_discovery(tmp_path):
    ref = {"id": 5, "label": "Wang2021_AdvMater", "doi": "10.1002/adma.202100001", "publisher": "wiley"}

    m_split, si_split = ref_output_paths(ref, tmp_path, layout="split-si", max_id=100)
    assert m_split == tmp_path / "main" / "005_Wang2021_AdvMater.pdf"
    assert si_split == tmp_path / "si" / "005_Wang2021_AdvMater_SI"

    m_pp, si_pp = ref_output_paths(ref, tmp_path, layout="per-paper", max_id=20)
    assert m_pp == tmp_path / "05_Wang2021_AdvMater" / "Wang2021_AdvMater.pdf"
    assert si_pp == tmp_path / "05_Wang2021_AdvMater" / "SI" / "Wang2021_AdvMater_SI"

    m_flat, si_flat = ref_output_paths(ref, tmp_path, layout="flat", max_id=20)
    assert m_flat == tmp_path / "05_Wang2021_AdvMater.pdf"
    assert si_flat == tmp_path / "05_Wang2021_AdvMater_SI"

    # Legacy flat 2-digit file discovered even when current run has max_id=120 & split-si
    legacy_pdf = tmp_path / "05_Wang2021_AdvMater.pdf"
    legacy_pdf.write_bytes(b"%PDF-1.4 legacy")
    legacy_si1 = tmp_path / "05_Wang2021_AdvMater_SI.pdf"
    legacy_si2 = tmp_path / "05_Wang2021_AdvMater_SI_2.xlsx"
    legacy_si_part = tmp_path / "05_Wang2021_AdvMater_SI_3.pdf.part"
    legacy_si1.write_bytes(b"%PDF-1.4 si")
    legacy_si2.write_bytes(b"PK\x03\x04")
    legacy_si_part.write_bytes(b"incomplete")

    found_main = find_existing_main_pdf(ref, tmp_path, layout="split-si", max_id=120)
    assert found_main == legacy_pdf

    found_si = find_existing_si_assets(ref, tmp_path, layout="split-si", max_id=120)
    assert set(found_si) == {legacy_si1, legacy_si2}

    # Sync back into RunStore
    store = RunStore(tmp_path)
    try:
        synced = store.sync_report_with_existing_files([{"id": 5, "label": "Wang2021_AdvMater", "doi": "10.1002/x", "publisher": "wiley"}], layout="split-si", max_id=120)
        assert synced[0]["main_path"] == "05_Wang2021_AdvMater.pdf"
        assert "downloaded" in synced[0]["pdf_status"]
        assert len(json.loads(synced[0]["si_paths"])) == 2
        stored = store.get_ref_result(5)
        assert stored is not None and stored["main_path"] == "05_Wang2021_AdvMater.pdf"
    finally:
        store.close()
