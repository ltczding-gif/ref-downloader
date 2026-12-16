"""Pipeline RunController: OA fast-lane handoff, round-robin scheduling, circuit breakers, and crash-safe persistence."""

from __future__ import annotations

import asyncio
import importlib
import random
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from ref_downloader.browser.barriers import ManualInterventionRequired, inspect_access_barrier
from ref_downloader.browser.capture import (
    close_page_quietly,
    is_session_closed_error,
    make_attempt,
)
from ref_downloader.browser.session import BrowserSessionManager
from ref_downloader.config import Config, load_config
from ref_downloader.events import EventBus, load_events_by_ref, now_iso
from ref_downloader.models import RefRecord, RunConfig, RunContext, current_ref
from ref_downloader.publishers.atypon import ATYPON_PUBLISHERS, try_atypon_pdf, try_ccs_si_asset
from ref_downloader.publishers.elsevier import (
    get_elsevier_si_links,
    try_elsevier_pdf,
    try_elsevier_si_download_all,
)
from ref_downloader.publishers.generic import (
    capture_multi_si_files,
    ensure_landing_page_for_si,
    get_si_links,
    try_click_pdf,
)
from ref_downloader.publishers.ieee import try_ieee_pdf
from ref_downloader.publishers.iop import IOP_PUBLISHERS, try_iop_pdf
from ref_downloader.publishers.longtail import (
    LONGTAIL_PUBLISHERS,
    longtail_extra_si_urls,
    try_longtail_pdf,
)
from ref_downloader.publishers.oa_preprints import OA_PREPRINT_PUBLISHERS, try_oa_preprint_pdf
from ref_downloader.publishers.ojs_cn import OJS_CN_PUBLISHERS, try_ojs_cn_pdf
from ref_downloader.publishers.registry import publisher_strategy
from ref_downloader.publishers.silverchair import SILVERCHAIR_PUBLISHERS, try_silverchair_pdf
from ref_downloader.publishers.springer import SPRINGER_PUBLISHERS, try_springer_pdf
from ref_downloader.publishers.urls import article_url, unique_preserve_order
from ref_downloader.queues.auto_retry import (
    AutoAssetDownloadManager,
    AutoManualRetryManager,
    row_needs_si_after_main_retry,
)
from ref_downloader.queues.manual import (
    AutoInteractionChannel,
    CLIInteractionChannel,
    InteractionChannel,
    ManualQueueManager,
)
from ref_downloader.state import (
    STATUS_ALREADY_EXISTS,
    STATUS_DOWNLOADED,
    STATUS_FAILED,
    STATUS_IGNORED,
    STATUS_MANUAL,
    STATUS_NOT_FOUND,
    RunStore,
    append_history_text,
    find_existing_main_pdf,
    find_existing_si_assets,
    ref_output_paths,
)

INSTITUTIONAL_PUBLISHERS: frozenset[str] = frozenset(
    {
        "acs",
        "elsevier",
        "cell",
        "lancet",
        "keai",
        "wiley",
        "rsc",
        "springer",
        "nature",
        "iop",
        "ecs",
        "ieee",
        "aip",
        "avs",
        "aps",
        "science",
        "pnas",
        "oup",
        "cup",
        "tandfonline",
        "sage",
        "acm",
        "asce",
        "spie",
        "asme",
        "osa",
        "optica",
        "annualreviews",
        "ccs",
    }
)

BREAKER_TRIP_REASONS: frozenset[str] = frozenset(
    {
        "institution_auth_redirect",
        "institutional_login_required",
        "cloudflare_challenge_page",
        "radware_bot_manager",
        "request_rejected_page",
        "elsevier_pdf_security_verification",
        "captcha_dom_detected",
        "challenge_title_detected",
        "captcha_timeout",
        "http_403",
        "http_429",
    }
)


def is_breaker_tripping_reason(reason: str) -> bool:
    r = (reason or "").strip().lower()
    if not r:
        return False
    if r in BREAKER_TRIP_REASONS:
        return True
    return any(tok in r for tok in ("403", "429", "auth_redirect", "login_required", "cloudflare", "radware", "request_rejected", "security_verification"))


def build_round_robin_deque(refs: list[dict[str, Any]]) -> deque[dict[str, Any]]:
    """Interleave refs across publishers in round-robin order to prevent per-site bursts."""
    buckets: dict[str, deque[dict[str, Any]]] = {}
    pub_order: list[str] = []
    for ref in refs:
        pub = str(ref.get("publisher") or "unknown").lower()
        if pub not in buckets:
            buckets[pub] = deque()
            pub_order.append(pub)
        buckets[pub].append(ref)

    out: deque[dict[str, Any]] = deque()
    remaining = True
    while remaining:
        remaining = False
        for pub in pub_order:
            q = buckets[pub]
            if q:
                out.append(q.popleft())
                if q:
                    remaining = True
    return out


def _normalize_ref_dict(ref: dict[str, Any] | RefRecord) -> dict[str, Any]:
    if isinstance(ref, RefRecord):
        return ref.to_dict()
    return dict(ref)


def _rel_str(path: Optional[Path], project_dir: Path) -> str:
    if path is None:
        return ""
    try:
        return path.resolve().relative_to(project_dir.resolve()).as_posix()
    except Exception:
        return str(path)


def _ensure_run_dir(project_dir: Path) -> Path:
    runs_root = project_dir / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)
    stem = datetime.now().strftime("%Y-%m-%d-%H%M%S")
    candidate = runs_root / stem
    idx = 1
    while candidate.exists():
        idx += 1
        candidate = runs_root / f"{stem}-{idx:02d}"
    candidate.mkdir(parents=True, exist_ok=False)
    return candidate


def _report_row_has_unresolved(row: dict[str, Any]) -> bool:
    status_text = f"{row.get('pdf_status', '')} {row.get('si_status', '')}".lower()
    return any(token in status_text for token in ("manual_pending", "failed", "not_found"))


def _report_row_has_scheduled_auto_retry(row: dict[str, Any]) -> bool:
    status_text = f"{row.get('pdf_status', '')} {row.get('si_status', '')}".lower()
    return "auto_retry=scheduled" in status_text or "auto_asset=scheduled" in status_text


def _report_row_has_actionable_unresolved(row: dict[str, Any]) -> bool:
    return _report_row_has_unresolved(row) and not _report_row_has_scheduled_auto_retry(row)


class RunController:
    """Orchestrates a complete reference download run using scoped ``RunContext`` state."""

    def __init__(
        self,
        project_dir: Path,
        refs: list[dict[str, Any] | RefRecord],
        *,
        cfg: Optional[Config] = None,
        run_config: Optional[RunConfig] = None,
        event_bus: Optional[EventBus] = None,
        store: Optional[RunStore] = None,
        interaction_channel: Optional[InteractionChannel] = None,
        jitter_range: tuple[float, float] = (1.5, 4.0),
        sso_probe_enabled: bool = True,
    ) -> None:
        self.project_dir = Path(project_dir)
        self.project_dir.mkdir(parents=True, exist_ok=True)
        self.cfg = cfg or load_config()
        self.run_config = run_config or RunConfig(
            layout=self.cfg.output.default_layout,  # type: ignore[arg-type]
            download_si=self.cfg.output.download_si,
            browser_backend=self.cfg.browser.backend,  # type: ignore[arg-type]
        )
        if self.run_config.main_only:
            self.run_config.download_si = False

        self.all_refs = [_normalize_ref_dict(r) for r in refs]
        self.max_id = max([int(r.get("id") or 1) for r in self.all_refs], default=1)
        self.run_dir = _ensure_run_dir(self.project_dir)
        self.event_bus = event_bus or EventBus(self.run_dir / "events.jsonl")
        self._owns_event_bus = event_bus is None
        self.store = store or RunStore(self.project_dir)
        self._owns_store = store is None

        if interaction_channel is not None:
            self.channel: InteractionChannel = interaction_channel
        elif self.run_config.auto_mode:
            self.channel = AutoInteractionChannel()
        else:
            self.channel = CLIInteractionChannel()

        self.jitter_range = jitter_range
        self.sso_probe_enabled = sso_probe_enabled

        self.paused_event = asyncio.Event()
        self.paused_event.set()
        self.run_ctx = RunContext(
            run_dir=self.run_dir,
            project_dir=self.project_dir,
            config=self.cfg,
            run_config=self.run_config,
            event_bus=self.event_bus,
            store=self.store,
            interaction_channel=self.channel,
            paused_event=self.paused_event,
            stop_requested=False,
        )
        self.manual_queue = ManualQueueManager(self.run_ctx, channel=self.channel)
        self.auto_manual_mgr = AutoManualRetryManager(self.run_ctx)
        self.auto_asset_mgr = AutoAssetDownloadManager(self.run_ctx)
        self.run_ctx.auto_manual_manager = self.auto_manual_mgr
        self.run_ctx.auto_asset_manager = self.auto_asset_mgr

        self.report: list[dict[str, Any]] = []

    def pause(self) -> None:
        self.paused_event.clear()
        self.event_bus.emit("run", "pause", "paused")

    def resume(self) -> None:
        self.paused_event.set()
        self.event_bus.emit("run", "resume", "running")

    def stop(self) -> None:
        self.run_ctx.stop_requested = True
        self.paused_event.set()
        cancel_fn = getattr(self.channel, "cancel_all", None)
        if callable(cancel_fn):
            cancel_fn("stop")
        self.event_bus.emit("run", "stop", "requested")

    def _filtered_refs(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for r in self.all_refs:
            status = str(r.get("status") or "verified").lower()
            if status not in ("verified", "pending", ""):
                continue
            if self.run_config.matches_ref(r):
                out.append(r)
        return out

    def _upsert_report_row(self, row: dict[str, Any]) -> None:
        ref_id = int(row["id"])
        for idx, existing in enumerate(self.report):
            if int(existing["id"]) == ref_id:
                self.report[idx] = row
                break
        else:
            self.report.append(row)
        self.store.upsert_ref_result(row)
        self.store.write_report_csv(self.report, run_dir=self.run_dir)
        self.event_bus.emit(
            "ref",
            "ref_update",
            str(row.get("pdf_status") or ""),
            detail=f"si={row.get('si_status', '')}",
            ref={"id": ref_id, "label": row.get("label"), "doi": row.get("doi"), "publisher": row.get("publisher")},
            extra={"row": dict(row)},
        )

    def _merge_report_rows(self, old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
        merged = dict(new)
        merged["retry_count"] = int(old.get("retry_count") or 0) + 1
        merged["session_restarts"] = int(old.get("session_restarts") or 0) + int(new.get("session_restarts") or 0)
        merged["session_last_error"] = new.get("session_last_error") or old.get("session_last_error", "")
        merged["pdf_history"] = append_history_text(old.get("pdf_history", ""), new.get("pdf_status", ""))
        merged["si_history"] = append_history_text(old.get("si_history", ""), new.get("si_status", ""))
        merged["oa_source"] = new.get("oa_source") or old.get("oa_source", "")
        merged["backend_used"] = new.get("backend_used") or old.get("backend_used", "")
        return self._finalize_row(merged)

    def _finalize_row(self, row: dict[str, Any]) -> dict[str, Any]:
        start_mono = row.pop("_ref_start_monotonic", None)
        if row.get("ref_started_at") and not row.get("ref_finished_at"):
            row["ref_finished_at"] = now_iso()
        if start_mono is not None and not row.get("ref_duration_s"):
            row["ref_duration_s"] = f"{time.monotonic() - float(start_mono):.1f}"
        strat = publisher_strategy(str(row.get("publisher") or ""))
        row.setdefault("publisher_strategy", strat["family"])
        row.setdefault("publisher_support", strat["support"])
        row.setdefault("publisher_min_test", strat["min_test"])
        row.setdefault("retry_count", 0)
        row.setdefault("session_restarts", 0)
        row.setdefault("session_last_error", "")
        row.setdefault("oa_source", "")
        row.setdefault("backend_used", "")
        row.setdefault("main_path", "")
        row.setdefault("si_paths", "[]")
        row["pdf_history"] = append_history_text(row.get("pdf_history", ""), row.get("pdf_status", ""))
        row["si_history"] = append_history_text(row.get("si_history", ""), row.get("si_status", ""))
        return row

    async def _run_lazy_zotero_dedup(self, refs: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
        mode = self.run_config.zotero_dedup
        if mode == "none" or not (self.cfg.zotero.db_path or "").strip():
            return {}
        try:
            dedup_mod = importlib.import_module("ref_downloader.zotero.dedup")
            apply_fn = getattr(dedup_mod, "apply_zotero_dedup", None)
            if callable(apply_fn):
                res = apply_fn(
                    refs,
                    self.project_dir,
                    cfg=self.cfg,
                    mode=mode,
                    layout=self.run_config.layout,
                    main_only=self.run_config.main_only or not self.run_config.download_si,
                    store=self.store,
                    max_id=self.max_id,
                )
                if asyncio.iscoroutine(res):
                    res = await res
                if isinstance(res, dict) and "decisions" in res:
                    return res.get("decisions") or {}
                return res or {}
        except ImportError:
            return {}
        except Exception as exc:
            self.event_bus.emit("zotero_dedup", "error", STATUS_FAILED, detail=str(exc)[:120])
        return {}

    async def _run_lazy_oa_fast_lane(self, refs: list[dict[str, Any]]) -> dict[str, Any]:
        if not self.cfg.oa.enabled or self.run_config.si_only:
            return {}
        try:
            oa_mod = importlib.import_module("ref_downloader.pipeline.oa_fast_lane")
            run_fn = getattr(oa_mod, "run_oa_fast_lane", None)
            if callable(run_fn):
                res = run_fn(
                    refs,
                    self.project_dir,
                    cfg=self.cfg,
                    layout=self.run_config.layout,
                    download_si=self.run_config.download_si and not self.run_config.main_only,
                    event_bus=self.event_bus,
                    store=self.store,
                    max_id=self.max_id,
                )
                if asyncio.iscoroutine(res):
                    res = await res
                return res or {}
        except ImportError:
            return {}
        except Exception as exc:
            self.event_bus.emit("oa_fast_lane", "error", STATUS_FAILED, detail=str(exc)[:120])
        return {}

    async def _dispatch_main_pdf(
        self,
        page: Any,
        ctx: Any,
        ref: dict[str, Any],
        dest: Path,
        *,
        backend: str,
    ) -> dict[str, Any]:
        doi = str(ref.get("doi") or "")
        pub = str(ref.get("publisher") or "").lower()
        using_cloak = backend == "cloak"
        auto_mode = self.run_config.auto_mode

        if pub in ("elsevier", "cell", "lancet", "keai"):
            return await try_elsevier_pdf(
                page,
                ctx,
                doi,
                dest,
                publisher=pub,
                cfg=self.cfg,
                auto_mode=auto_mode,
                using_cloak=using_cloak,
                event_bus=self.event_bus,
                ref=ref,
            )
        if pub == "ieee":
            return await try_ieee_pdf(
                page,
                ctx,
                doi,
                dest,
                cfg=self.cfg,
                auto_mode=auto_mode,
                using_cloak=using_cloak,
                event_bus=self.event_bus,
                ref=ref,
            )
        if pub in SILVERCHAIR_PUBLISHERS:
            return await try_silverchair_pdf(
                page,
                ctx,
                doi,
                pub,
                dest,
                cfg=self.cfg,
                auto_mode=auto_mode,
                using_cloak=using_cloak,
                event_bus=self.event_bus,
                ref=ref,
            )
        if pub in ATYPON_PUBLISHERS:
            return await try_atypon_pdf(
                page,
                ctx,
                doi,
                pub,
                dest,
                cfg=self.cfg,
                auto_mode=auto_mode,
                using_cloak=using_cloak,
                event_bus=self.event_bus,
                ref=ref,
            )
        if pub in SPRINGER_PUBLISHERS:
            return await try_springer_pdf(
                page,
                ctx,
                doi,
                pub,
                dest,
                cfg=self.cfg,
                auto_mode=auto_mode,
                using_cloak=using_cloak,
                event_bus=self.event_bus,
                ref=ref,
            )
        if pub in IOP_PUBLISHERS:
            return await try_iop_pdf(
                page,
                ctx,
                doi,
                pub,
                dest,
                cfg=self.cfg,
                auto_mode=auto_mode,
                using_cloak=using_cloak,
                event_bus=self.event_bus,
                ref=ref,
            )
        if pub in OA_PREPRINT_PUBLISHERS:
            return await try_oa_preprint_pdf(
                page,
                ctx,
                doi,
                pub,
                dest,
                cfg=self.cfg,
                auto_mode=auto_mode,
                using_cloak=using_cloak,
                event_bus=self.event_bus,
                ref=ref,
            )
        if pub in OJS_CN_PUBLISHERS:
            return await try_ojs_cn_pdf(
                page,
                ctx,
                doi,
                pub,
                dest,
                cfg=self.cfg,
                auto_mode=auto_mode,
                using_cloak=using_cloak,
                event_bus=self.event_bus,
                ref=ref,
            )
        if pub in LONGTAIL_PUBLISHERS:
            return await try_longtail_pdf(
                page,
                ctx,
                doi,
                pub,
                dest,
                cfg=self.cfg,
                auto_mode=auto_mode,
                using_cloak=using_cloak,
                event_bus=self.event_bus,
                ref=ref,
            )
        return await try_click_pdf(
            page,
            ctx,
            doi,
            pub,
            dest,
            stage="main_pdf",
            cfg=self.cfg,
            auto_mode=auto_mode,
            using_cloak=using_cloak,
            event_bus=self.event_bus,
            ref=ref,
        )

    async def _download_si_for_ref(
        self,
        page: Any,
        ctx: Any,
        ref: dict[str, Any],
        si_base: Path,
        *,
        main_pdf_path: Optional[Path],
        backend: str,
    ) -> dict[str, Any]:
        doi = str(ref.get("doi") or "")
        pub = str(ref.get("publisher") or "").lower()
        using_cloak = backend == "cloak"
        auto_mode = self.run_config.auto_mode

        try:
            await ensure_landing_page_for_si(
                page,
                doi,
                pub,
                auto_mode=auto_mode,
                cfg=self.cfg,
                event_bus=self.event_bus,
                ref=ref,
            )

            if pub == "ccs":
                si_attempt = await try_ccs_si_asset(
                    page,
                    ctx,
                    doi,
                    si_base,
                    stage="si",
                    main_pdf_path=main_pdf_path,
                    cfg=self.cfg,
                    auto_mode=auto_mode,
                    event_bus=self.event_bus,
                    ref=ref,
                )
                if si_attempt["state"] == STATUS_DOWNLOADED:
                    return {
                        "state": STATUS_DOWNLOADED,
                        "si_status": f"non_pdf_asset_saved ({si_attempt.get('asset_ext', '')}, {si_attempt['size_kb']} KB)",
                        "files": [si_attempt.get("asset_path", "")],
                    }
                return si_attempt

            if pub in ("elsevier", "cell"):
                dl_all = await try_elsevier_si_download_all(
                    page,
                    si_base,
                    stage="si",
                    cfg=self.cfg,
                    event_bus=self.event_bus,
                    ref=ref,
                )
                if dl_all["state"] == STATUS_DOWNLOADED:
                    return {
                        "state": STATUS_DOWNLOADED,
                        "si_status": f"non_pdf_asset_saved ({dl_all.get('asset_ext', '.zip')}, {dl_all['size_kb']} KB)",
                        "files": [dl_all.get("asset_path", "")],
                    }
                si_links = await get_elsevier_si_links(page, doi=doi, ctx=ctx, cfg=self.cfg)
            else:
                si_links = await get_si_links(page, pub, doi, ctx, event_bus=self.event_bus, ref=ref)
                extra_si = longtail_extra_si_urls(doi, pub)
                if extra_si:
                    si_links = unique_preserve_order(si_links + extra_si)

            verified_no_si = {d.lower() for d in self.cfg.user.verified_no_si_dois if d}
            if not si_links:
                if doi.lower() in verified_no_si:
                    return {"state": STATUS_IGNORED, "si_status": "not_applicable (verified_no_si)", "files": []}
                return {"state": STATUS_NOT_FOUND, "si_status": STATUS_NOT_FOUND, "files": []}

            return await capture_multi_si_files(
                page,
                ctx,
                ref,
                si_base,
                si_links,
                main_pdf_path=main_pdf_path,
                cfg=self.cfg,
                auto_mode=auto_mode,
                using_cloak=using_cloak,
                event_bus=self.event_bus,
            )
        except ManualInterventionRequired as exc:
            self.event_bus.emit("si", "barrier", STATUS_MANUAL, url=exc.url, detail=exc.reason, ref=ref)
            return make_attempt(STATUS_MANUAL, exc.reason, auto_retry_page=page if auto_mode else None)

    async def download_one(
        self,
        ctx: Any,
        ref: dict[str, Any],
        *,
        backend: str = "edge",
    ) -> dict[str, Any]:
        """Download Main PDF + multi-file SI for one reference on its own page."""
        ref_id = int(ref["id"])
        label = str(ref.get("label") or f"Ref{ref_id:02d}")
        doi = str(ref.get("doi") or "")
        pub = str(ref.get("publisher") or "unknown").lower()

        pdf_dest, si_base = ref_output_paths(
            ref,
            self.project_dir,
            layout=self.run_config.layout,
            max_id=self.max_id,
        )
        stored_row = self.store.get_ref_result(ref_id) or {}

        result: dict[str, Any] = {
            "id": ref_id,
            "label": label,
            "doi": doi,
            "publisher": pub,
            "ref_started_at": now_iso(),
            "ref_finished_at": "",
            "ref_duration_s": "",
            "_ref_start_monotonic": time.monotonic(),
            "pdf_status": "skipped",
            "si_status": "not_attempted",
            "main_path": stored_row.get("main_path", ""),
            "si_paths": stored_row.get("si_paths_json", "[]"),
            "oa_source": stored_row.get("oa_source", ""),
            "backend_used": backend,
            "pdf_history": stored_row.get("pdf_history", ""),
            "si_history": stored_row.get("si_history", ""),
            "retry_count": int(stored_row.get("retry_count") or 0),
        }

        token = current_ref.set(ref)
        keep_page = False
        page = await ctx.new_page()
        active_item = {"page": page, "id": ref_id, "label": label}
        self.run_ctx.active_main_pages.append(active_item)

        self.event_bus.emit("ref", "start", "start", detail=f"backend={backend}", ref=ref)
        try:
            if not doi:
                result["pdf_status"] = "failed (no DOI)"
                return self._finalize_row(result)

            ignored_dois = {d.lower() for d in self.cfg.institution.ignored_access_dois if d}
            if doi.lower() in ignored_dois:
                result["pdf_status"] = "ignored (ignored_institution_access)"
                result["si_status"] = "ignored (ignored_institution_access)"
                return self._finalize_row(result)

            existing_main = find_existing_main_pdf(
                ref,
                self.project_dir,
                layout=self.run_config.layout,
                max_id=self.max_id,
                stored_main_path=result["main_path"],
            )

            if self.run_config.si_only or ref.get("_skip_main_download"):
                if existing_main is not None:
                    result["main_path"] = _rel_str(existing_main, self.project_dir)
                    result["pdf_status"] = STATUS_ALREADY_EXISTS
                elif stored_row.get("pdf_status"):
                    result["pdf_status"] = stored_row["pdf_status"]
                else:
                    result["pdf_status"] = "skipped (si_only)"
            elif existing_main is not None:
                result["main_path"] = _rel_str(existing_main, self.project_dir)
                result["pdf_status"] = STATUS_ALREADY_EXISTS
            else:
                try:
                    pdf_attempt = await self._dispatch_main_pdf(page, ctx, ref, pdf_dest, backend=backend)
                except ManualInterventionRequired as exc:
                    pdf_attempt = make_attempt(
                        STATUS_MANUAL,
                        exc.reason,
                        auto_retry_page=page if self.run_config.auto_mode else None,
                    )
                if pdf_attempt["state"] == STATUS_DOWNLOADED:
                    existing_main = pdf_dest
                    result["main_path"] = _rel_str(pdf_dest, self.project_dir)
                    result["pdf_status"] = f"downloaded ({pdf_attempt['size_kb']} KB)"
                    if pub == "elsevier":
                        self.manual_queue.mark_elsevier_hot("main_pdf_downloaded")
                elif pdf_attempt["state"] == STATUS_MANUAL:
                    reason = pdf_attempt.get("reason") or "manual_pending"
                    result["_barrier_reason"] = reason
                    if self.run_config.auto_mode:
                        retry_page = pdf_attempt.get("auto_retry_page") or page
                        sched = await self.auto_manual_mgr.schedule(
                            ctx,
                            retry_page,
                            pdf_dest,
                            "main_pdf",
                            reason,
                            ref,
                        )
                        if retry_page is page:
                            keep_page = True
                        status_detail = f"{reason}; auto_retry=scheduled" if sched.get("auto_retry_scheduled") else reason
                        result["pdf_status"] = f"manual_pending ({status_detail})"
                    else:
                        target_page = pdf_attempt.get("manual_page") or page
                        if target_page is page:
                            keep_page = True
                        self.manual_queue.preserve_page(target_page, ref, "main_pdf", reason)
                        result["pdf_status"] = f"manual_pending ({reason})"
                    result["si_status"] = "skipped (manual_pending)"
                    return self._finalize_row(result)
                else:
                    reason = pdf_attempt.get("reason") or "failed"
                    result["_barrier_reason"] = reason
                    result["pdf_status"] = f"failed ({reason})"
                    result["si_status"] = "skipped (main_failed)"
                    return self._finalize_row(result)

            # SI stage
            if not self.run_config.download_si or self.run_config.main_only:
                result["si_status"] = "skipped (main_only)"
                return self._finalize_row(result)

            existing_si = find_existing_si_assets(
                ref,
                self.project_dir,
                layout=self.run_config.layout,
                max_id=self.max_id,
            )
            if existing_si:
                result["si_status"] = f"{STATUS_ALREADY_EXISTS} ({existing_si[0].name})"
                result["si_paths"] = [ _rel_str(p, self.project_dir) for p in existing_si ]
                return self._finalize_row(result)

            try:
                si_res = await self._download_si_for_ref(
                    page,
                    ctx,
                    ref,
                    si_base,
                    main_pdf_path=existing_main,
                    backend=backend,
                )
            except ManualInterventionRequired as exc:
                si_res = make_attempt(
                    STATUS_MANUAL,
                    exc.reason,
                    auto_retry_page=page if self.run_config.auto_mode else None,
                )
            except Exception as exc:
                if is_session_closed_error(exc):
                    raise
                si_res = make_attempt(STATUS_FAILED, f"browser error: {str(exc)[:60]}")
            if si_res["state"] == STATUS_DOWNLOADED:
                result["si_status"] = si_res.get("si_status") or f"downloaded ({si_res.get('size_kb', 0)} KB)"
                saved_paths = [Path(p) for p in si_res.get("files") or [] if p]
                result["si_paths"] = [_rel_str(p, self.project_dir) for p in saved_paths]
            elif si_res["state"] in (STATUS_NOT_FOUND, STATUS_IGNORED):
                result["si_status"] = si_res.get("si_status") or STATUS_NOT_FOUND
            elif si_res["state"] == STATUS_MANUAL:
                si_reason = si_res.get("reason") or "manual_pending"
                if self.run_config.auto_mode:
                    retry_page = si_res.get("auto_retry_page") or page
                    sched = await self.auto_manual_mgr.schedule(
                        ctx,
                        retry_page,
                        si_base.with_name(f"{si_base.name}.pdf"),
                        "si",
                        si_reason,
                        ref,
                        main_pdf_path=existing_main,
                    )
                    if retry_page is page:
                        keep_page = True
                    result["si_status"] = f"manual_pending ({si_reason}; auto_retry=scheduled)" if sched.get("auto_retry_scheduled") else f"manual_pending ({si_reason})"
                else:
                    target_page = si_res.get("manual_page") or page
                    if target_page is page:
                        keep_page = True
                    self.manual_queue.preserve_page(target_page, ref, "si", si_reason)
                    result["si_status"] = f"manual_pending ({si_reason})"
            else:
                result["si_status"] = f"failed ({si_res.get('reason', 'si_failed')})"

            return self._finalize_row(result)
        finally:
            current_ref.reset(token)
            try:
                self.run_ctx.active_main_pages.remove(active_item)
            except ValueError:
                pass
            if not keep_page:
                await close_page_quietly(page)

    async def _pre_run_sso_health_check(
        self,
        session_mgr: BrowserSessionManager,
        pending_refs: list[dict[str, Any]],
    ) -> None:
        if not self.sso_probe_enabled or self.run_config.auto_mode:
            return
        seen_pubs: set[str] = set()
        for ref in pending_refs:
            pub = str(ref.get("publisher") or "").lower()
            doi = str(ref.get("doi") or "")
            if not doi or pub not in INSTITUTIONAL_PUBLISHERS or pub in seen_pubs:
                continue
            seen_pubs.add(pub)
            backend = session_mgr.select_backend_for_publisher(pub)
            if backend != "edge":
                continue
            try:
                ctx = await session_mgr.get_context("edge")
                probe_page = await ctx.new_page()
                try:
                    probe_url = article_url(doi, pub)
                    await probe_page.goto(probe_url, wait_until="domcontentloaded", timeout=8_000)
                    barrier = await inspect_access_barrier(probe_page, stage="main_pdf", cfg=self.cfg)
                    if barrier and barrier.get("kind") == "auth_redirect":
                        self.event_bus.emit("sso_probe", "auth_required", "manual_pending", url=barrier["url"], detail=pub)
                        await self.channel.prompt_sso_login(pub, barrier["url"])
                finally:
                    await close_page_quietly(probe_page)
            except Exception:
                continue

    def _write_postmortem(self) -> None:
        try:
            report_mod = importlib.import_module("ref_downloader.export.report")
            write_fn = getattr(report_mod, "export_postmortem_md", None) or getattr(report_mod, "write_postmortem", None)
            if callable(write_fn):
                write_fn(
                    self.project_dir,
                    run_dir=self.run_dir,
                    store=self.store,
                    report_rows=self.report,
                    events_path=self.run_dir / "events.jsonl",
                )
                return
        except ImportError:
            pass
        except Exception:
            pass

        # Built-in fallback postmortem writer
        events_by_ref = load_events_by_ref(self.run_dir / "events.jsonl")
        total = len(self.report)
        ok = sum(1 for r in self.report if any(x in (r.get("pdf_status") or "") for x in ("downloaded", "already_exists")))
        fail = sum(1 for r in self.report if "failed" in (r.get("pdf_status") or ""))
        manual = sum(1 for r in self.report if "manual_pending" in (r.get("pdf_status") or ""))
        si_ok = sum(1 for r in self.report if any(x in (r.get("si_status") or "") for x in ("downloaded", "already_exists", "non_pdf_asset_saved")))
        lines = [
            "# Postmortem",
            "",
            f"- Finished at: {now_iso()}",
            f"- Project: `{self.project_dir}`",
            f"- Total refs: {total}",
            f"- Main ok: {ok}/{total} (failed={fail}, manual={manual})",
            f"- SI ok: {si_ok}/{total}",
            f"- Tracked event refs: {len(events_by_ref)}",
        ]
        (self.run_dir / "postmortem.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    async def run(self) -> dict[str, Any]:
        """Execute the full download pipeline and guarantee atomic persistence on exit."""
        filtered_refs = self._filtered_refs()
        run_id = self.run_dir.name
        self.store.start_run(run_id, len(filtered_refs), layout=self.run_config.layout)

        session_mgr: Optional[BrowserSessionManager] = None
        stop_after_current = False

        try:
            if self.run_config.dry_run:
                summary = {
                    "run_id": run_id,
                    "dry_run": True,
                    "total_refs": len(filtered_refs),
                    "publishers": sorted({str(r.get("publisher") or "unknown") for r in filtered_refs}),
                }
                return summary

            dedup_decisions = await self._run_lazy_zotero_dedup(filtered_refs)
            oa_candidates: list[dict[str, Any]] = []
            for ref in filtered_refs:
                ref_id = int(ref["id"])
                dec = dedup_decisions.get(ref_id)
                if dec and dec.get("matched") and dec.get("skip_main"):
                    stored = self.store.get_ref_result(ref_id) or {}
                    row = self._finalize_row(
                        {
                            "id": ref_id,
                            "label": ref.get("label", ""),
                            "doi": ref.get("doi", ""),
                            "publisher": ref.get("publisher", "unknown"),
                            "pdf_status": stored.get("pdf_status") or f"{STATUS_ALREADY_EXISTS} (zotero_{dec.get('action', 'skip')})",
                            "si_status": stored.get("si_status") or ("skipped_zotero" if dec.get("skip_si") else "not_attempted"),
                            "main_path": stored.get("main_path") or "",
                            "si_paths": stored.get("si_paths_json") or "[]",
                            "backend_used": "zotero_dedup",
                        }
                    )
                    self._upsert_report_row(row)
                    if not dec.get("skip_si") and self.run_config.download_si and not self.run_config.oa_only:
                        ref_copy = dict(ref)
                        ref_copy["_skip_main_download"] = True
                        oa_candidates.append(ref_copy)
                else:
                    oa_candidates.append(ref)

            oa_summary = await self._run_lazy_oa_fast_lane(
                [r for r in oa_candidates if not r.get("_skip_main_download")]
            )
            oa_downloaded_ids = {int(r["id"]) for r in (oa_summary.get("downloaded") or [])}
            oa_existing_ids = {int(r["id"]) for r in (oa_summary.get("already_exists") or [])}

            pending_browser_refs: list[dict[str, Any]] = []
            for ref in oa_candidates:
                ref_id = int(ref["id"])
                if ref.get("_skip_main_download"):
                    pending_browser_refs.append(ref)
                    continue
                if ref_id in oa_downloaded_ids or ref_id in oa_existing_ids:
                    stored = self.store.get_ref_result(ref_id) or {}
                    existing_main = find_existing_main_pdf(
                        ref,
                        self.project_dir,
                        layout=self.run_config.layout,
                        max_id=self.max_id,
                        stored_main_path=str(stored.get("main_path") or ""),
                    )
                    existing_si = find_existing_si_assets(
                        ref,
                        self.project_dir,
                        layout=self.run_config.layout,
                        max_id=self.max_id,
                    )
                    size_kb = (existing_main.stat().st_size // 1024) if existing_main else 0
                    pdf_status = stored.get("pdf_status") or (
                        f"{STATUS_DOWNLOADED} ({size_kb} KB)" if ref_id in oa_downloaded_ids else STATUS_ALREADY_EXISTS
                    )
                    row = self._finalize_row(
                        {
                            "id": ref_id,
                            "label": ref.get("label", ""),
                            "doi": ref.get("doi", ""),
                            "publisher": ref.get("publisher", "unknown"),
                            "pdf_status": pdf_status,
                            "si_status": stored.get("si_status") or (
                                f"{STATUS_ALREADY_EXISTS} ({existing_si[0].name})"
                                if existing_si
                                else ("skipped (main_only)" if not self.run_config.download_si else "not_attempted")
                            ),
                            "main_path": _rel_str(existing_main, self.project_dir) if existing_main else str(stored.get("main_path") or ""),
                            "si_paths": [_rel_str(p, self.project_dir) for p in existing_si],
                            "oa_source": str(stored.get("oa_source") or ref.get("oa_source") or ""),
                            "backend_used": "oa_fast_lane" if ref_id in oa_downloaded_ids else "",
                        }
                    )
                    self._upsert_report_row(row)
                    if self.run_config.download_si and not existing_si and not self.run_config.oa_only:
                        pending_browser_refs.append(ref)
                    continue
                if self.run_config.oa_only:
                    row = self._finalize_row(
                        {
                            "id": ref_id,
                            "label": ref.get("label", ""),
                            "doi": ref.get("doi", ""),
                            "publisher": ref.get("publisher", "unknown"),
                            "pdf_status": "skipped (oa_only)",
                            "si_status": "skipped (oa_only)",
                        }
                    )
                    self._upsert_report_row(row)
                    continue
                pending_browser_refs.append(ref)

            if pending_browser_refs:
                from playwright.async_api import Error as PlaywrightError, async_playwright

                if not self.run_config.auto_mode and self.cfg.browser.use_default_edge_profile and not (self.cfg.browser.cdp_url or "").strip():
                    proceed = await self.channel.prompt_browser_ready(
                        "Using default Edge profile — close other Microsoft Edge windows before continuing."
                    )
                    if not proceed:
                        self.run_ctx.stop_requested = True

                if not self.run_ctx.stop_requested:
                    async with async_playwright() as pw:
                        session_mgr = BrowserSessionManager(
                            pw,
                            self.cfg,
                            requested_backend=self.run_config.browser_backend,
                            event_bus=self.event_bus,
                        )
                        await self._pre_run_sso_health_check(session_mgr, pending_browser_refs)
                        queue = build_round_robin_deque(pending_browser_refs)

                        while queue and not self.run_ctx.stop_requested:
                            await self.paused_event.wait()
                            if self.run_ctx.stop_requested:
                                break

                            # If all remaining queued refs belong to cooled-down publishers, sleep interruptibly
                            if self.run_config.auto_mode and all(
                                self.run_ctx.get_breaker(str(r.get("publisher") or "unknown")).is_open()
                                for r in queue
                            ):
                                min_rem = min(
                                    self.run_ctx.get_breaker(str(r.get("publisher") or "unknown")).remaining_cooldown()
                                    for r in queue
                                )
                                sleep_until = time.monotonic() + min_rem
                                self.event_bus.emit("circuit_breaker", "cooldown_wait", "sleeping", detail=f"seconds={min_rem:.1f}")
                                while time.monotonic() < sleep_until and not self.run_ctx.stop_requested:
                                    await asyncio.sleep(min(0.5, max(0.05, sleep_until - time.monotonic())))
                                if self.run_ctx.stop_requested:
                                    break

                            ref = queue.popleft()
                            pub = str(ref.get("publisher") or "unknown").lower()
                            breaker = self.run_ctx.get_breaker(pub)

                            if self.run_config.auto_mode and breaker.is_open():
                                queue.append(ref)
                                continue

                            backend = session_mgr.select_backend_for_publisher(pub)
                            ctx = await session_mgr.get_context(backend)

                            if self.run_config.auto_mode:
                                await self.auto_manual_mgr.drain(ctx, self.report, wait=False)
                                await self.auto_asset_mgr.drain(self.report, wait=False)

                            session_restarts = 0
                            session_last_error = ""
                            row: Optional[dict[str, Any]] = None

                            while True:
                                try:
                                    res = await self.download_one(ctx, ref, backend=backend)
                                    barrier_reason = res.pop("_barrier_reason", "")
                                    # Lazy Edge <-> CloakBrowser auto-routing on challenge/login barriers
                                    alt_backend = session_mgr.should_switch(backend, barrier_reason)
                                    if alt_backend is not None and not res.get("main_path"):
                                        # Drop stale manual/auto-retry page from the failed first backend before retrying
                                        stale_id = int(ref["id"])
                                        kept_manual = []
                                        for mp in self.run_ctx.manual_pages:
                                            if int(mp.get("id") or 0) == stale_id:
                                                await close_page_quietly(mp.get("page"))
                                            else:
                                                kept_manual.append(mp)
                                        self.run_ctx.manual_pages = kept_manual
                                        for item in list(self.auto_manual_mgr.pending_items):
                                            if int((item.get("ref") or {}).get("id") or 0) == stale_id:
                                                try:
                                                    self.auto_manual_mgr.pending_items.remove(item)
                                                except ValueError:
                                                    pass
                                                item["result_pushed"] = True
                                                t = item.get("task")
                                                if t and not t.done():
                                                    t.cancel()
                                                await close_page_quietly(item.get("page"))
                                        ctx = await session_mgr.switch_backend(backend, alt_backend)
                                        backend = alt_backend
                                        res = await self.download_one(ctx, ref, backend=backend)
                                        barrier_reason = res.pop("_barrier_reason", "")

                                    row = res
                                    if any(x in (row.get("pdf_status") or "") for x in ("downloaded", "already_exists")):
                                        breaker.record_success()
                                    elif is_breaker_tripping_reason(barrier_reason):
                                        tripped = breaker.record_failure(barrier_reason)
                                        if tripped:
                                            self.event_bus.emit(
                                                "circuit_breaker",
                                                "tripped",
                                                barrier_reason,
                                                detail=f"publisher={pub}",
                                                ref=ref,
                                            )
                                            if not self.run_config.auto_mode:
                                                ans = await self.channel.prompt_sso_login(pub, article_url(str(ref.get("doi") or ""), pub))
                                                if ans == "continue":
                                                    breaker.reset()
                                            else:
                                                # Auto mode: switch backend or cool down 180s
                                                switch_to = session_mgr.should_switch(backend, barrier_reason)
                                                if switch_to:
                                                    ctx = await session_mgr.switch_backend(backend, switch_to)
                                                    breaker.reset()
                                    break
                                except PlaywrightError as exc:
                                    err_msg = str(exc)[:120]
                                    if is_session_closed_error(exc) and session_restarts < 1:
                                        session_restarts += 1
                                        session_last_error = err_msg
                                        await self.auto_manual_mgr.cancel_all("session_restart", self.report)
                                        await self.auto_asset_mgr.cancel_all("session_restart", self.report)
                                        self.manual_queue.clear("session_restart")
                                        ctx = await session_mgr.restart_context(backend, err_msg)
                                        continue
                                    existing_main_disk = find_existing_main_pdf(
                                        ref,
                                        self.project_dir,
                                        layout=self.run_config.layout,
                                        max_id=self.max_id,
                                    )
                                    if existing_main_disk is not None:
                                        stored_rec = self.store.get_ref_result(int(ref["id"])) or {}
                                        prev_pdf_status = str(stored_rec.get("pdf_status") or "").strip()
                                        if not prev_pdf_status or "failed" in prev_pdf_status.lower():
                                            prev_pdf_status = f"{STATUS_ALREADY_EXISTS} ({existing_main_disk.name})"
                                        row = self._finalize_row(
                                            {
                                                "id": ref["id"],
                                                "label": ref.get("label", ""),
                                                "doi": ref.get("doi", ""),
                                                "publisher": pub,
                                                "pdf_status": prev_pdf_status,
                                                "si_status": f"failed (browser error: {err_msg[:60]})",
                                                "main_path": _rel_str(existing_main_disk, self.project_dir),
                                                "oa_source": str(stored_rec.get("oa_source") or ""),
                                                "backend_used": backend,
                                                "session_restarts": session_restarts,
                                                "session_last_error": session_last_error or err_msg,
                                            }
                                        )
                                    else:
                                        row = self._finalize_row(
                                            {
                                                "id": ref["id"],
                                                "label": ref.get("label", ""),
                                                "doi": ref.get("doi", ""),
                                                "publisher": pub,
                                                "pdf_status": f"failed (browser error: {err_msg[:60]})",
                                                "si_status": "skipped",
                                                "backend_used": backend,
                                                "session_restarts": session_restarts,
                                                "session_last_error": session_last_error or err_msg,
                                            }
                                        )
                                    break

                            if row is not None:
                                row["session_restarts"] = int(row.get("session_restarts") or 0) + session_restarts
                                if session_last_error:
                                    row["session_last_error"] = session_last_error
                                self._upsert_report_row(row)

                            if self.run_config.fail_fast and row is not None and _report_row_has_actionable_unresolved(row):
                                stop_after_current = True
                                await self.auto_manual_mgr.cancel_all("fail_fast_stop", self.report)
                                await self.auto_asset_mgr.cancel_all("fail_fast_stop", self.report)
                                break

                            if not self.run_config.auto_mode:
                                await self.manual_queue.flush(
                                    ctx,
                                    filtered_refs,
                                    self.report,
                                    lambda r: ref_output_paths(r, self.project_dir, layout=self.run_config.layout, max_id=self.max_id)[0],
                                    lambda c, r: self.download_one(c, r, backend=backend),
                                    self._merge_report_rows,
                                    lambda _rep, rw: self._upsert_report_row(rw),
                                    force=False,
                                    trigger=f"after [{int(ref['id']):02d}] {ref.get('label', '')}",
                                )

                            if queue and not self.run_ctx.stop_requested:
                                lo, hi = self.jitter_range
                                if hi > 0:
                                    await asyncio.sleep(random.uniform(max(0.0, lo), max(lo, hi)))

                        if not stop_after_current and not self.run_ctx.stop_requested:
                            async def _redownload_with_ref_backend(_ctx: Any, target_ref: dict[str, Any]) -> dict[str, Any]:
                                ref_backend = session_mgr.select_backend_for_publisher(str(target_ref.get("publisher") or ""))
                                ref_ctx = await session_mgr.get_context(ref_backend)
                                return await self.download_one(ref_ctx, target_ref, backend=ref_backend)

                            if not self.run_config.auto_mode:
                                if self.manual_queue.clean_pages():
                                    first_pub = str(self.run_ctx.manual_pages[0].get("publisher") or "")
                                    flush_backend = session_mgr.select_backend_for_publisher(first_pub)
                                    flush_ctx = await session_mgr.get_context(flush_backend)
                                    await self.manual_queue.flush(
                                        flush_ctx,
                                        filtered_refs,
                                        self.report,
                                        lambda r: ref_output_paths(r, self.project_dir, layout=self.run_config.layout, max_id=self.max_id)[0],
                                        _redownload_with_ref_backend,
                                        self._merge_report_rows,
                                        lambda _rep, rw: self._upsert_report_row(rw),
                                        force=True,
                                        trigger="final manual queue",
                                    )
                            else:
                                await self.auto_asset_mgr.drain(self.report, wait=True)
                                if self.auto_manual_mgr.tasks or self.auto_manual_mgr.pending_items or self.auto_manual_mgr.active_items:
                                    await self.auto_manual_mgr.drain(None, self.report, wait=True)
                                # Follow-up SI sweep for refs whose main PDF succeeded during auto retry
                                swept_any = False
                                for ref in filtered_refs:
                                    rrow = next((x for x in self.report if int(x["id"]) == int(ref["id"])), None)
                                    if rrow and row_needs_si_after_main_retry(rrow) and self.run_config.download_si:
                                        swept_any = True
                                        ref_backend = session_mgr.select_backend_for_publisher(str(ref.get("publisher") or ""))
                                        ref_ctx = await session_mgr.get_context(ref_backend)
                                        si_res = await self.download_one(ref_ctx, ref, backend=ref_backend)
                                        merged = self._merge_report_rows(rrow, si_res)
                                        self._upsert_report_row(merged)
                                if swept_any:
                                    await self.auto_asset_mgr.drain(self.report, wait=True)
                                    await self.auto_manual_mgr.drain(None, self.report, wait=True)
        finally:
            if session_mgr is not None:
                await session_mgr.close_all()
            if self.report:
                self.store.sync_report_with_existing_files(
                    self.report,
                    layout=self.run_config.layout,
                    max_id=self.max_id,
                )
                self.store.write_report_csv(self.report, run_dir=self.run_dir)
                self._write_postmortem()
            if self.run_config.dry_run:
                final_status = "dry_run"
            elif self.run_ctx.stop_requested:
                final_status = "stopped"
            else:
                final_status = "completed"
            self.store.finish_run(run_id, status=final_status)
            self.event_bus.emit("run", "run_finished", final_status, detail=f"refs={len(self.report)}")
            self.event_bus.flush()
            if self._owns_event_bus:
                self.event_bus.close()
            if self._owns_store:
                self.store.close()

        return {
            "run_id": run_id,
            "project_dir": str(self.project_dir),
            "run_dir": str(self.run_dir),
            "total_refs": len(filtered_refs),
            "rows": self.report,
        }


__all__ = [
    "BREAKER_TRIP_REASONS",
    "INSTITUTIONAL_PUBLISHERS",
    "RunController",
    "build_round_robin_deque",
    "is_breaker_tripping_reason",
]
