"""FastAPI application factory and RunSessionManager for interactive GUI runs."""

from __future__ import annotations

import asyncio
import json
import math
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI

from ref_downloader import APP_NAME, __version__
from ref_downloader.config import (
    Config,
    config_to_dict,
    is_fail_fast_env,
    load_config,
    save_local_config,
    user_agent_from,
)
from ref_downloader.events import EventBus
from ref_downloader.export.bib_ris import export_bibtex, export_ris
from ref_downloader.export.manifest import export_manifest_json
from ref_downloader.export.report import export_report_md
from ref_downloader.models import RunConfig, looks_like_doi, normalize_doi
from ref_downloader.pipeline.extract import extract_references
from ref_downloader.pipeline.inputs import ensure_project_input_compatible, load_project_raw, resolve_batch_inputs
from ref_downloader.pipeline.runner import INSTITUTIONAL_PUBLISHERS, RunController
from ref_downloader.pipeline.validate import validate_references
from ref_downloader.publishers.registry import publisher_strategy
from ref_downloader.queues.manual import GUIInteractionChannel
from ref_downloader.state import (
    RunStore,
    atomic_write_text,
    find_existing_main_pdf,
    find_existing_si_assets,
)
from ref_downloader.zotero.dedup import index_zotero_pdfs
from ref_downloader.zotero.rdf_export import export_zotero_rdf


def validate_config_updates(updates: dict[str, Any]) -> None:
    """Validate config update fields before persisting to config.local.toml."""
    if not isinstance(updates, dict):
        raise ValueError("Config payload must be a JSON object")

    for section_name in ("crossref", "zotero", "browser", "institution", "user", "network", "oa", "output", "grobid"):
        if section_name in updates and not isinstance(updates[section_name], dict):
            raise ValueError(f"Config section [{section_name}] must be an object")

    crossref = updates.get("crossref")
    if isinstance(crossref, dict) and "mailto" in crossref:
        mailto = crossref["mailto"]
        if not isinstance(mailto, str) or not mailto.strip():
            raise ValueError("crossref.mailto must be a non-empty string")

    browser = updates.get("browser")
    if isinstance(browser, dict):
        if "backend" in browser:
            backend = str(browser["backend"]).strip().lower() if isinstance(browser["backend"], str) else ""
            if backend not in {"auto", "edge", "cloak"}:
                raise ValueError("browser.backend must be one of: auto, edge, cloak")
        if "cloak_human_preset" in browser:
            preset = str(browser["cloak_human_preset"]).strip().lower() if isinstance(browser["cloak_human_preset"], str) else ""
            if preset not in {"default", "careful"}:
                raise ValueError("browser.cloak_human_preset must be one of: default, careful")

    output = updates.get("output")
    if isinstance(output, dict) and "default_layout" in output:
        layout = str(output["default_layout"]).strip().lower() if isinstance(output["default_layout"], str) else ""
        if layout not in {"split-si", "per-paper", "flat"}:
            raise ValueError("output.default_layout must be one of: split-si, per-paper, flat")

    network = updates.get("network")
    if isinstance(network, dict):
        if "api_proxy" in network:
            ap = network["api_proxy"]
            if not isinstance(ap, str) or not ap.strip():
                raise ValueError("network.api_proxy must be a non-empty string")
        if "request_timeout_s" in network:
            ts = network["request_timeout_s"]
            if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(float(ts)) or float(ts) <= 0:
                raise ValueError("network.request_timeout_s must be a finite number > 0")
        if "bypass_clash_for_publishers" in network and not isinstance(network["bypass_clash_for_publishers"], bool):
            raise ValueError("network.bypass_clash_for_publishers must be a boolean")
        for list_field in ("publisher_bypass_domains", "extra_bypass_domains"):
            if list_field in network:
                val = network[list_field]
                if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                    raise ValueError(f"network.{list_field} must be a list of strings")

    oa = updates.get("oa")
    if isinstance(oa, dict):
        if "max_concurrency" in oa:
            mc = oa["max_concurrency"]
            if isinstance(mc, bool) or not isinstance(mc, int) or mc < 1:
                raise ValueError("oa.max_concurrency must be an integer >= 1")
        for bool_field in ("enabled", "allow_accepted_version", "verify_pdf_metadata"):
            if bool_field in oa and not isinstance(oa[bool_field], bool):
                raise ValueError(f"oa.{bool_field} must be a boolean")

    if isinstance(browser, dict):
        for bool_field in ("use_default_edge_profile", "disable_extensions", "cloak_humanize", "cloak_geoip"):
            if bool_field in browser and not isinstance(browser[bool_field], bool):
                raise ValueError(f"browser.{bool_field} must be a boolean")

    if isinstance(output, dict) and "download_si" in output and not isinstance(output["download_si"], bool):
        raise ValueError("output.download_si must be a boolean")

    for sec_name, str_fields in (
        ("zotero", ("db_path", "storage_dir", "base_attachment_path")),
        ("browser", ("edge_profile_dir", "cdp_url", "cloak_profile_dir", "cloak_proxy")),
        ("grobid", ("url",)),
    ):
        sec = updates.get(sec_name)
        if isinstance(sec, dict):
            for sf in str_fields:
                if sf in sec and not isinstance(sec[sf], str):
                    raise ValueError(f"{sec_name}.{sf} must be a string")

    for sec_name, list_fields in (
        ("institution", ("auth_hosts", "auth_url_fragments", "auth_page_titles", "auth_loading_titles", "ignored_access_dois")),
        ("user", ("verified_no_si_dois",)),
    ):
        sec = updates.get(sec_name)
        if isinstance(sec, dict):
            for lf in list_fields:
                if lf in sec:
                    val = sec[lf]
                    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                        raise ValueError(f"{sec_name}.{lf} must be a list of strings")


class RunSessionManager:
    """Owns the shared EventBus, active RunController, GUIInteractionChannel, and preview state."""

    def __init__(self, config_path: Optional[Path] = None) -> None:
        self.config_path: Optional[Path] = Path(config_path).expanduser() if config_path else None
        self.cfg: Config = load_config(self.config_path)
        self.event_bus: EventBus = EventBus()
        self.loop: Optional[asyncio.AbstractEventLoop] = None

        self.active_controller: Optional[RunController] = None
        self.active_task: Optional[asyncio.Task[Any]] = None
        self.interaction_channel: Optional[GUIInteractionChannel] = None

        self.run_state: str = "idle"  # idle | running | paused | completed | stopped | error
        self.active_run_id: str = ""
        self.active_project_dir: Optional[Path] = None
        self.known_project_dirs: list[Path] = []
        self.preview_state: dict[str, Any] = {}
        self.rows_by_id: dict[int, dict[str, Any]] = {}
        self.last_error: str = ""

    def _remember_project_dir(self, path: Optional[Path]) -> None:
        if path is None:
            return
        resolved = Path(path).expanduser().resolve()
        if resolved not in self.known_project_dirs:
            self.known_project_dirs.append(resolved)

    def reload_config(self) -> Config:
        self.cfg = load_config(self.config_path)
        return self.cfg

    def get_config_payload(self) -> dict[str, Any]:
        self.reload_config()
        return {
            "config": config_to_dict(self.cfg),
            "source_files": self.cfg.source_files,
        }

    def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        validate_config_updates(updates)
        target = self.config_path if self.config_path is not None else None
        saved_path = save_local_config(updates, target_path=target)
        self.reload_config()
        return {
            "ok": True,
            "saved_path": str(saved_path),
            "config": config_to_dict(self.cfg),
        }

    def is_running(self) -> bool:
        return self.active_task is not None and not self.active_task.done()

    def snapshot_state(self) -> dict[str, Any]:
        rows = sorted(self.rows_by_id.values(), key=lambda r: int(r.get("id") or 0))
        pending_hitl = (
            self.interaction_channel.pending_requests()
            if self.interaction_channel is not None
            else []
        )
        pending_hitl_details = (
            self.interaction_channel.pending_details()
            if self.interaction_channel is not None
            else []
        )
        return {
            "app": APP_NAME,
            "version": __version__,
            "run_state": self.run_state,
            "run_id": self.active_run_id,
            "project_dir": str(self.active_project_dir) if self.active_project_dir else "",
            "pending_hitl": pending_hitl,
            "pending_hitl_details": pending_hitl_details,
            "last_error": self.last_error,
            "rows": rows,
        }

    def _forward_controller_event(self, evt: dict[str, Any]) -> None:
        if evt.get("action") == "ref_update" and isinstance(evt.get("row"), dict):
            row = dict(evt["row"])
            rid = int(row["id"])
            self.rows_by_id[rid] = row
        reserved = {"timestamp", "stage", "action", "result", "url", "detail", "ref_id", "label", "doi", "publisher"}
        extra = {k: v for k, v in evt.items() if k not in reserved}
        ref_meta = None
        if evt.get("ref_id") is not None:
            ref_meta = {
                "id": evt.get("ref_id"),
                "label": evt.get("label"),
                "doi": evt.get("doi"),
                "publisher": evt.get("publisher"),
            }
        self.event_bus.emit(
            str(evt.get("stage") or "run"),
            str(evt.get("action") or "event"),
            str(evt.get("result") or ""),
            url=str(evt.get("url") or ""),
            detail=str(evt.get("detail") or ""),
            ref=ref_meta,
            extra=extra or None,
        )

    async def preview(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Resolve Mode A/B input, extract + validate + check OA/Zotero/disk status."""
        self.reload_config()
        raw_input = str(payload.get("input") or "").strip() or None
        zot_col = str(payload.get("zotero_collection") or "").strip()
        pdf_dir_raw = str(payload.get("pdf_dir") or "").strip()
        pdf_dir = Path(pdf_dir_raw).expanduser() if pdf_dir_raw else None
        output_dir_raw = str(payload.get("output_dir") or "").strip()
        mode = str(payload.get("mode") or "auto").strip().lower()
        single = bool(payload.get("single", False))
        layout = str(payload.get("layout") or self.cfg.output.default_layout).strip().lower()
        no_oa = bool(payload.get("no_oa", False))

        def _sync_preview() -> dict[str, Any]:
            resolved = resolve_batch_inputs(
                raw_input,
                zotero_collection=zot_col,
                pdf_dir=pdf_dir,
                mode=mode,
                single=single,
                cfg=self.cfg,
            )
            project_name = resolved["project_name"]
            if output_dir_raw:
                out_root = Path(output_dir_raw).expanduser().resolve()
                project_dir = out_root / project_name
            elif resolved.get("pdf_path") is not None:
                pdf_p = Path(resolved["pdf_path"])
                out_root = pdf_p.parent / f"{pdf_p.stem}_refs"
                project_dir = out_root / project_name
            else:
                out_root = Path.cwd() / f"{project_name}_refs"
                project_dir = out_root / project_name

            project_dir.mkdir(parents=True, exist_ok=True)
            raw_path = project_dir / "refs_raw.json"
            val_path = project_dir / "refs_validated.json"
            existing_raw = load_project_raw(raw_path)

            if resolved["mode"] == "b":
                raw_data = resolved["refs_raw"]
            else:
                raw_data = extract_references(
                    resolved["parent_doi"],
                    user_agent_from(self.cfg),
                    cfg=self.cfg,
                    pdf_path=resolved.get("pdf_path"),
                )
            if existing_raw is not None:
                ensure_project_input_compatible(existing_raw, raw_data)
            atomic_write_text(raw_path, json.dumps(raw_data, ensure_ascii=False, indent=2) + "\n")

            existing_val = json.loads(val_path.read_text(encoding="utf-8")) if val_path.is_file() else None
            val_data = validate_references(
                raw_data,
                cfg=self.cfg,
                existing_validated=existing_val,
                enrich_oa=(not no_oa) and self.cfg.oa.enabled,
            )
            atomic_write_text(val_path, json.dumps(val_data, ensure_ascii=False, indent=2) + "\n")

            refs = val_data.get("references", []) or []
            max_id = max((int(r.get("id") or 1) for r in refs), default=99)

            zot_index: dict[str, list[Path]] = {}
            zdb_raw = (self.cfg.zotero.db_path or "").strip()
            if zdb_raw:
                zdb_p = Path(zdb_raw).expanduser()
                if zdb_p.is_file():
                    z_stor = (
                        Path(self.cfg.zotero.storage_dir).expanduser()
                        if (self.cfg.zotero.storage_dir or "").strip()
                        else None
                    )
                    try:
                        from ref_downloader.zotero.dedup import resolve_zotero_base_dir

                        z_base = resolve_zotero_base_dir(
                            getattr(self.cfg.zotero, "base_attachment_path", ""), zdb_p
                        )
                        zot_index = index_zotero_pdfs(zdb_p, z_stor, z_base, auto_detect_base=False)
                    except Exception:
                        zot_index = {}

            preview_rows: list[dict[str, Any]] = []
            est_seconds = 0.0
            for ref in refs:
                rid = int(ref["id"])
                doi_norm = normalize_doi(str(ref.get("doi") or ""))
                pub = str(ref.get("publisher") or "unknown").lower()
                strat = publisher_strategy(pub)
                on_disk = find_existing_main_pdf(ref, project_dir, layout=layout, max_id=max_id) is not None
                si_disk = len(find_existing_si_assets(ref, project_dir, layout=layout, max_id=max_id)) > 0
                in_zotero = bool(doi_norm and doi_norm in zot_index)
                has_oa = bool(ref.get("oa_pdf_url"))

                if on_disk:
                    est_seconds += 0.1
                elif has_oa:
                    est_seconds += 1.5
                elif pub in INSTITUTIONAL_PUBLISHERS:
                    est_seconds += 8.0
                else:
                    est_seconds += 5.0

                preview_rows.append(
                    {
                        **ref,
                        "oa_available": has_oa,
                        "in_zotero": in_zotero,
                        "on_disk": on_disk,
                        "si_on_disk": si_disk,
                        "tier": strat.get("support", "unknown"),
                        "strategy_family": strat.get("family", "longtail"),
                    }
                )

            return {
                "ok": True,
                "mode": resolved["mode"],
                "project_dir": str(project_dir),
                "raw_path": str(raw_path),
                "validated_path": str(val_path),
                "parent_doi": val_data.get("parent_doi", ""),
                "parent_title": val_data.get("parent_title", ""),
                "summary": val_data.get("summary", {}),
                "estimated_seconds": round(est_seconds, 1),
                "refs": preview_rows,
            }

        res = await asyncio.to_thread(_sync_preview)
        self.preview_state = {
            "project_dir": res["project_dir"],
            "validated_path": res["validated_path"],
            "raw_path": res["raw_path"],
            "parent_doi": res["parent_doi"],
            "parent_title": res["parent_title"],
            "mode": res["mode"],
            "refs": res["refs"],
        }
        self._remember_project_dir(Path(res["project_dir"]))
        if self.active_project_dir is None:
            self.active_project_dir = Path(res["project_dir"])
        return res

    async def start_run(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.is_running():
            raise RuntimeError("A download run is already active")

        self.reload_config()
        proj_raw = str(payload.get("project_dir") or self.preview_state.get("project_dir") or "").strip()
        if not proj_raw:
            raise ValueError("project_dir is required (run Preview first or provide project_dir)")
        project_dir = Path(proj_raw).expanduser()
        val_path = project_dir / "refs_validated.json"
        if not val_path.is_file():
            raise FileNotFoundError(f"refs_validated.json not found in {project_dir}")

        val_data = json.loads(val_path.read_text(encoding="utf-8"))
        refs: list[dict[str, Any]] = val_data.get("references", []) or []

        ref_ids_raw = payload.get("ref_ids")
        only_ids: Optional[set[int]] = None
        if isinstance(ref_ids_raw, list):
            if len(ref_ids_raw) == 0:
                raise ValueError("At least one reference must be selected in ref_ids")
            only_ids = {int(x) for x in ref_ids_raw}

        layout = str(payload.get("layout") or self.cfg.output.default_layout).strip().lower()
        if layout not in {"split-si", "per-paper", "flat"}:
            raise ValueError(f"Invalid layout: {layout!r}")
        zot_dedup = str(payload.get("zotero_dedup") or "none").strip().lower()
        if zot_dedup not in {"none", "skip", "si-only", "link", "copy"}:
            raise ValueError(f"Invalid zotero_dedup mode: {zot_dedup!r}")
        browser_backend = str(payload.get("browser_backend") or self.cfg.browser.backend).strip().lower()
        if browser_backend not in {"auto", "edge", "cloak"}:
            raise ValueError(f"Invalid browser_backend: {browser_backend!r}")
        download_si = bool(payload.get("download_si", self.cfg.output.download_si))
        oa_only = bool(payload.get("oa_only", False))
        main_only = bool(payload.get("main_only", False))
        si_only = bool(payload.get("si_only", False))
        auto_mode = bool(payload.get("auto_mode", False))
        fail_fast = bool(payload.get("fail_fast", False)) or is_fail_fast_env()
        dry_run = bool(payload.get("dry_run", False))
        no_oa = bool(payload.get("no_oa", False)) or (payload.get("enable_oa") is False)
        eff_cfg = replace(self.cfg, oa=replace(self.cfg.oa, enabled=False)) if no_oa else self.cfg

        run_cfg = RunConfig(
            layout=layout,  # type: ignore[arg-type]
            auto_mode=auto_mode,
            fail_fast=fail_fast,
            dry_run=dry_run,
            oa_only=oa_only,
            main_only=main_only,
            si_only=si_only,
            only_ids=only_ids,
            zotero_dedup=zot_dedup,  # type: ignore[arg-type]
            browser_backend=browser_backend,  # type: ignore[arg-type]
            download_si=download_si and not main_only,
        )

        return await self._launch_controller(project_dir, refs, run_cfg, cfg=eff_cfg)

    async def start_retry(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.is_running():
            raise RuntimeError("A download run is already active")

        self.reload_config()
        proj_raw = str(payload.get("project_dir") or self.active_project_dir or self.preview_state.get("project_dir") or "").strip()
        if not proj_raw:
            raise ValueError("project_dir is required for retry")
        project_dir = Path(proj_raw).expanduser()
        val_path = project_dir / "refs_validated.json"
        if not val_path.is_file():
            raise FileNotFoundError(f"refs_validated.json not found in {project_dir}")

        val_data = json.loads(val_path.read_text(encoding="utf-8"))
        refs: list[dict[str, Any]] = val_data.get("references", []) or []

        store = RunStore(project_dir)
        try:
            rows_by_id = {int(r["ref_id"]): r for r in store.get_all_ref_results()}
        finally:
            store.close()

        si_only = bool(payload.get("si_only", False))
        failed_only = bool(payload.get("failed_only", True))
        browser_backend = str(payload.get("browser") or payload.get("browser_backend") or "cloak").strip().lower()
        if browser_backend not in {"auto", "edge", "cloak"}:
            raise ValueError(f"Invalid browser_backend: {browser_backend!r}")
        auto_mode = bool(payload.get("auto_mode", False))
        fail_fast = bool(payload.get("fail_fast", False)) or is_fail_fast_env()
        layout = str(payload.get("layout") or self.cfg.output.default_layout).strip().lower()
        if layout not in {"split-si", "per-paper", "flat"}:
            raise ValueError(f"Invalid layout: {layout!r}")

        selected_ids: set[int] = set()
        for ref in refs:
            rid = int(ref["id"])
            row = rows_by_id.get(rid) or self.rows_by_id.get(rid)
            if not row:
                selected_ids.add(rid)
                continue
            pdf_st = str(row.get("pdf_status") or "").lower()
            si_st = str(row.get("si_status") or "").lower()
            if si_only:
                if not any(x in si_st for x in ("downloaded", "already_exists", "non_pdf_asset_saved", "not_applicable", "ignored")):
                    selected_ids.add(rid)
            elif failed_only:
                if "failed" in pdf_st or "manual_pending" in pdf_st or "failed" in si_st or "manual_pending" in si_st:
                    selected_ids.add(rid)
            else:
                if not any(x in pdf_st for x in ("downloaded", "already_exists", "ignored")):
                    selected_ids.add(rid)

        if not selected_ids:
            return {"ok": True, "retried_count": 0, "message": "No unresolved refs to retry"}

        run_cfg = RunConfig(
            layout=layout,  # type: ignore[arg-type]
            auto_mode=auto_mode,
            fail_fast=fail_fast,
            si_only=si_only,
            only_ids=selected_ids,
            browser_backend=browser_backend,  # type: ignore[arg-type]
            download_si=self.cfg.output.download_si,
        )
        return await self._launch_controller(project_dir, refs, run_cfg)

    async def _launch_controller(
        self,
        project_dir: Path,
        refs: list[dict[str, Any]],
        run_cfg: RunConfig,
        *,
        cfg: Optional[Config] = None,
    ) -> dict[str, Any]:
        channel = GUIInteractionChannel(self.event_bus)
        controller = RunController(
            project_dir,
            refs,
            cfg=cfg or self.cfg,
            run_config=run_cfg,
            interaction_channel=channel,
        )
        controller.event_bus.add_listener(self._forward_controller_event)

        self.active_controller = controller
        self.interaction_channel = channel
        self.active_project_dir = project_dir
        self._remember_project_dir(project_dir)
        self.active_run_id = controller.run_dir.name
        self.run_state = "running"
        self.last_error = ""
        self.rows_by_id = {}
        for ref in refs:
            if run_cfg.matches_ref(ref) and str(ref.get("status") or "verified") in ("verified", "pending", ""):
                rid = int(ref["id"])
                self.rows_by_id[rid] = {
                    "id": rid,
                    "label": ref.get("label", ""),
                    "doi": ref.get("doi", ""),
                    "publisher": ref.get("publisher", "unknown"),
                    "pdf_status": "queued",
                    "si_status": "queued" if run_cfg.download_si else "skipped (main_only)",
                    "main_path": "",
                    "si_paths": "[]",
                    "oa_source": ref.get("oa_source") or "",
                    "backend_used": "",
                }

        initial_rows = sorted(self.rows_by_id.values(), key=lambda r: int(r["id"]))
        self.event_bus.emit(
            "run",
            "run_started",
            "running",
            detail=f"run_id={self.active_run_id} refs={len(self.rows_by_id)}",
            extra={
                "run_id": self.active_run_id,
                "project_dir": str(project_dir),
                "total_refs": len(self.rows_by_id),
                "rows": initial_rows,
            },
        )

        async def _runner() -> None:
            try:
                res = await controller.run()
                for row in res.get("rows", []) or []:
                    self.rows_by_id[int(row["id"])] = dict(row)
                self.run_state = "stopped" if controller.run_ctx.stop_requested else "completed"
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                self.run_state = "error"
                self.event_bus.emit("run", "run_error", "error", detail=self.last_error)

        self.active_task = asyncio.create_task(_runner())
        return {
            "ok": True,
            "run_id": self.active_run_id,
            "project_dir": str(project_dir),
            "total_refs": len(self.rows_by_id),
            "rows": initial_rows,
        }

    def pause(self) -> dict[str, Any]:
        if (
            self.active_controller is not None
            and self.is_running()
            and self.run_state != "stopped"
            and not self.active_controller.run_ctx.stop_requested
        ):
            self.active_controller.pause()
            self.run_state = "paused"
            return {"ok": True, "run_state": self.run_state}
        return {"ok": False, "run_state": self.run_state}

    def resume(self) -> dict[str, Any]:
        if (
            self.active_controller is not None
            and self.is_running()
            and self.run_state != "stopped"
            and not self.active_controller.run_ctx.stop_requested
        ):
            self.active_controller.resume()
            self.run_state = "running"
            return {"ok": True, "run_state": self.run_state}
        return {"ok": False, "run_state": self.run_state}

    def stop(self) -> dict[str, Any]:
        if self.active_controller is not None and self.is_running():
            self.active_controller.stop()
            self.run_state = "stopped"
            return {"ok": True, "run_state": self.run_state}
        return {"ok": False, "run_state": self.run_state}

    def resolve_hitl(self, request_id: str, action: str) -> bool:
        if self.interaction_channel is None:
            return False
        return self.interaction_channel.resolve(request_id, action)

    async def focus_ref(self, ref_id: int) -> bool:
        if self.active_controller is None:
            return False
        from ref_downloader.queues.manual import bring_page_to_front

        return await bring_page_to_front(self.active_controller.run_ctx, ref_id)

    def mark_no_si(self, doi: str) -> dict[str, Any]:
        if not looks_like_doi(doi):
            raise ValueError(f"Invalid DOI: {doi}")
        norm = normalize_doi(doi)
        if not norm:
            raise ValueError("Invalid DOI")
        self.reload_config()
        existing = list(self.cfg.user.verified_no_si_dois or [])
        lowered = {d.lower() for d in existing}
        if norm not in lowered:
            existing.append(norm)
            save_local_config(
                {"user": {"verified_no_si_dois": existing}},
                target_path=self.config_path,
            )
            self.reload_config()
        updated_rows: list[dict[str, Any]] = []
        for row in self.rows_by_id.values():
            if normalize_doi(str(row.get("doi") or "")) == norm:
                row["si_status"] = "not_applicable (verified_no_si)"
                updated_rows.append(dict(row))
                self.event_bus.emit(
                    "ref",
                    "ref_update",
                    str(row.get("pdf_status") or ""),
                    detail=f"si={row['si_status']}",
                    ref={"id": row.get("id"), "label": row.get("label"), "doi": row.get("doi"), "publisher": row.get("publisher")},
                    extra={"row": dict(row)},
                )
        # Persist updated si_status into RunStore so subsequent /api/export reflects verified_no_si
        proj_dir = self.active_project_dir or (
            Path(str(self.preview_state["project_dir"]))
            if isinstance(self.preview_state, dict) and self.preview_state.get("project_dir")
            else None
        )
        if proj_dir is not None and (proj_dir / "run_state.sqlite").is_file():
            store = RunStore(proj_dir)
            try:
                touched = False
                for rec in store.as_report_rows():
                    if normalize_doi(str(rec.get("doi") or "")) == norm:
                        rec["si_status"] = "not_applicable (verified_no_si)"
                        store.upsert_ref_result(rec)
                        touched = True
                for row in updated_rows:
                    if store.get_ref_result(int(row["id"])) is None:
                        store.upsert_ref_result(row)
                        touched = True
                if touched and (proj_dir / "download_report.csv").is_file():
                    store.write_report_csv()
            finally:
                store.close()
        return {"ok": True, "doi": norm, "verified_no_si_dois": self.cfg.user.verified_no_si_dois}

    def export_project(self, project_dir_str: Optional[str], formats: list[str]) -> dict[str, Any]:
        proj_raw = (project_dir_str or (str(self.active_project_dir) if self.active_project_dir else "") or str(self.preview_state.get("project_dir") or "")).strip()
        if not proj_raw:
            raise ValueError("project_dir is required for export")
        project_dir = Path(proj_raw).expanduser()
        val_path = project_dir / "refs_validated.json"
        raw_path = project_dir / "refs_raw.json"
        refs: list[dict[str, Any]] = []
        parent_doi = ""
        parent_title = ""
        if val_path.is_file():
            val = json.loads(val_path.read_text(encoding="utf-8"))
            refs = val.get("references", []) or []
            parent_doi = str(val.get("parent_doi") or "")
            parent_title = str(val.get("parent_title") or "")
        elif raw_path.is_file():
            raw = json.loads(raw_path.read_text(encoding="utf-8"))
            refs = raw.get("references", []) or []
            parent_doi = str(raw.get("parent_doi") or "")
            parent_title = str(raw.get("parent_title") or "")

        store = RunStore(project_dir)
        try:
            rows = store.sync_report_with_existing_files(layout=self.cfg.output.default_layout)
        finally:
            store.close()
        if not refs and rows:
            refs = rows

        written: dict[str, str] = {}
        for fmt in formats or ["zotero-rdf", "bib", "ris", "md", "json"]:
            f = fmt.strip().lower()
            if f in ("zotero-rdf", "rdf", "zotero"):
                written["zotero-rdf"] = str(export_zotero_rdf(refs, rows, project_dir))
            elif f == "bib":
                written["bib"] = str(export_bibtex(refs, rows, project_dir))
            elif f == "ris":
                written["ris"] = str(export_ris(refs, rows, project_dir))
            elif f in ("md", "report"):
                written["md"] = str(export_report_md(refs, rows, project_dir, parent_doi=parent_doi, parent_title=parent_title))
            elif f == "json":
                written["json"] = str(export_manifest_json(refs, rows, project_dir, parent_doi=parent_doi, parent_title=parent_title, layout=self.cfg.output.default_layout))
        return {"ok": True, "project_dir": str(project_dir), "exported": written}

    async def shutdown(self) -> None:
        if self.active_controller is not None and self.is_running():
            self.active_controller.stop()
            if self.active_task is not None:
                try:
                    await asyncio.wait_for(self.active_task, timeout=3.0)
                except Exception:
                    cancel_fn = getattr(self.active_task, "cancel", None)
                    if callable(cancel_fn):
                        cancel_fn()
        if self.interaction_channel is not None:
            self.interaction_channel.cancel_all("skip")
        self.event_bus.close()


def create_app(config_path: Optional[Path] = None) -> FastAPI:
    """Create the FastAPI GUI application with lifespan cleanup."""
    manager = RunSessionManager(config_path=config_path)

    @asynccontextmanager
    async def _lifespan(app: FastAPI):
        manager.loop = asyncio.get_running_loop()
        app.state.session_manager = manager
        try:
            yield
        finally:
            await manager.shutdown()

    app = FastAPI(
        title=f"{APP_NAME} GUI",
        version=__version__,
        lifespan=_lifespan,
    )
    app.state.session_manager = manager

    from ref_downloader.gui.routes import router

    app.include_router(router)
    return app


__all__ = [
    "RunSessionManager",
    "create_app",
]
