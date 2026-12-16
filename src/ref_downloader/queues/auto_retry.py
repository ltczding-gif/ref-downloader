"""Background auto-manual retry & bypassed httpx asset download managers."""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from ref_downloader.browser.barriers import inspect_access_barrier
from ref_downloader.browser.capture import (
    DL_TIMEOUT_MS,
    close_page_quietly,
    download_asset_via_httpx,
    download_asset_via_urllib,
    fetch_pdf_from_viewer,
    is_elsevier_ars_asset_url,
    is_session_closed_error,
    make_attempt,
    try_direct_pdf,
)
from ref_downloader.models import RunContext
from ref_downloader.publishers.elsevier import (
    ELSEVIER_POPUP_POLL_MS,
    ELSEVIER_TRANSIENT_POPUP_REASONS,
    find_elsevier_pdf_selector,
    is_elsevier_article_surface,
    wait_for_elsevier_popup_after_click,
    wait_for_elsevier_popup_surface_ready,
)
from ref_downloader.publishers.urls import is_probable_pdf_source_url, lower_unquoted, url_asset_extension
from ref_downloader.state import STATUS_DOWNLOADED, STATUS_FAILED, STATUS_MANUAL, append_history_text

AUTO_MANUAL_RETRY_WAIT_MS = 60_000
AUTO_MANUAL_RETRY_TIMEOUT_MS = 20_000
ACS_MAIN_AUTO_MANUAL_RETRY_TIMEOUT_MS = 90_000
AUTO_MANUAL_RETRY_MAX_CONCURRENT = 3
AUTO_MANUAL_RETRY_MAX_PENDING = 8
AUTO_MANUAL_FINAL_DRAIN_TIMEOUT_MS = 25_000
AUTO_MANUAL_TRANSIENT_ATTEMPTS = max(
    1,
    int(os.environ.get("REF_DOWNLOADER_AUTO_MANUAL_TRANSIENT_ATTEMPTS", "3")),
)
AUTO_MANUAL_TRANSIENT_RETRY_WAIT_MS = int(
    os.environ.get("REF_DOWNLOADER_AUTO_MANUAL_TRANSIENT_RETRY_WAIT_MS", str(AUTO_MANUAL_RETRY_WAIT_MS))
)

ELSEVIER_DEFERRED_CLICK_ATTEMPTS = max(
    1,
    int(os.environ.get("REF_DOWNLOADER_ELSEVIER_DEFERRED_CLICK_ATTEMPTS", "5")),
)
ELSEVIER_DEFERRED_CLICK_INTERVAL_MS = int(
    os.environ.get("REF_DOWNLOADER_ELSEVIER_DEFERRED_CLICK_INTERVAL_MS", "5500")
)
ELSEVIER_DEFERRED_CLICK_TIMEOUT_MS = int(
    os.environ.get("REF_DOWNLOADER_ELSEVIER_DEFERRED_CLICK_TIMEOUT_MS", "30000")
)

AUTO_ASSET_DOWNLOAD_MAX_CONCURRENT = int(os.environ.get("REF_DOWNLOADER_AUTO_ASSET_MAX_CONCURRENT", "3"))
AUTO_ASSET_DOWNLOAD_MAX_PENDING = int(os.environ.get("REF_DOWNLOADER_AUTO_ASSET_MAX_PENDING", "8"))
AUTO_ASSET_FINAL_DRAIN_TIMEOUT_MS = int(os.environ.get("REF_DOWNLOADER_AUTO_ASSET_FINAL_DRAIN_TIMEOUT_MS", "180000"))
ASSET_HTTPX_TIMEOUT_MS = int(os.environ.get("REF_DOWNLOADER_ELSEVIER_ASSET_CURL_TIMEOUT_MS", "180000"))
ASSET_URLLIB_TIMEOUT_MS = int(os.environ.get("REF_DOWNLOADER_ELSEVIER_ASSET_URLLIB_TIMEOUT_MS", "180000"))


def is_transient_auto_manual_reason(reason: str) -> bool:
    lowered = (reason or "").lower()
    return any(token in lowered for token in ELSEVIER_TRANSIENT_POPUP_REASONS)


def auto_manual_retry_timeout_ms(item: dict[str, Any]) -> int:
    stage = item.get("stage") or ""
    reason = item.get("reason") or ""
    ref = item.get("ref") or {}
    url = lower_unquoted(item.get("url") or "")
    timeout = AUTO_MANUAL_RETRY_TIMEOUT_MS
    if (
        stage == "main_pdf"
        and reason == "viewer_capture_failed"
        and (ref.get("publisher") or "") == "acs"
        and "pubs.acs.org/doi/pdf/" in url
    ):
        timeout = ACS_MAIN_AUTO_MANUAL_RETRY_TIMEOUT_MS
    if (
        stage == "main_pdf"
        and (
            (ref.get("publisher") or "") == "elsevier"
            or "sciencedirect.com" in url
            or "sciencedirectassets.com" in url
        )
        and is_transient_auto_manual_reason(reason)
    ):
        return max(
            timeout,
            ELSEVIER_DEFERRED_CLICK_TIMEOUT_MS + ELSEVIER_POPUP_POLL_MS + 5_000,
        )
    return timeout


def row_needs_si_after_main_retry(row: dict[str, Any]) -> bool:
    pdf_status = row.get("pdf_status") or ""
    si_status = row.get("si_status") or ""
    if not any(token in pdf_status for token in ("downloaded", "already_exists")):
        return False
    if any(
        token in si_status
        for token in ("downloaded", "already_exists", "non_pdf_asset_saved", "not_applicable", "ignored")
    ):
        return False
    return "manual_pending" in si_status or si_status in ("", "not_attempted", "skipped", "skipped (manual_pending)")


class AutoManualRetryManager:
    """P1 FIX: Honors ``max_attempts = AUTO_MANUAL_TRANSIENT_ATTEMPTS`` (3) for transient reasons."""

    def __init__(
        self,
        run_ctx: RunContext,
        *,
        transient_attempts: int = AUTO_MANUAL_TRANSIENT_ATTEMPTS,
        retry_wait_ms: int = AUTO_MANUAL_RETRY_WAIT_MS,
        transient_rewait_ms: int = AUTO_MANUAL_TRANSIENT_RETRY_WAIT_MS,
    ) -> None:
        self.run_ctx = run_ctx
        self.transient_attempts = max(1, transient_attempts)
        self.retry_wait_ms = max(0, retry_wait_ms)
        self.transient_rewait_ms = max(0, transient_rewait_ms)
        self.pending_items: list[dict[str, Any]] = []
        self.active_items: list[dict[str, Any]] = []
        self.tasks: set[asyncio.Task[Any]] = set()
        self.results: list[dict[str, Any]] = []
        self._sem: Optional[asyncio.Semaphore] = None

    def _get_sem(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(AUTO_MANUAL_RETRY_MAX_CONCURRENT)
        return self._sem

    def _emit(
        self,
        stage: str,
        action: str,
        result: str,
        url: str = "",
        detail: str = "",
        ref: Optional[dict[str, Any]] = None,
    ) -> None:
        if self.run_ctx.event_bus is not None:
            self.run_ctx.event_bus.emit(stage, action, result, url=url, detail=detail, ref=ref)

    def _verified_no_si_dois(self) -> set[str]:
        cfg = self.run_ctx.config
        if cfg is None or not getattr(cfg, "user", None):
            return set()
        return {str(d).lower() for d in cfg.user.verified_no_si_dois if d}

    def max_attempts_for_item(self, item: dict[str, Any]) -> int:
        reason = item.get("reason") or ""
        if is_transient_auto_manual_reason(reason):
            return self.transient_attempts
        return 1

    def _push_result(self, item: dict[str, Any], attempt: dict[str, Any]) -> None:
        if item.get("result_pushed"):
            return
        item["result_pushed"] = True
        self.results.append(
            {
                "ref": dict(item.get("ref") or {}),
                "stage": item.get("stage") or "main_pdf",
                "reason": item.get("reason") or "manual_pending",
                "dest": str(item.get("dest") or ""),
                "attempt": dict(attempt),
            }
        )

    async def _enforce_capacity(self) -> bool:
        self.pending_items = [it for it in self.pending_items if it.get("page") and not it["page"].is_closed()]
        self.active_items = [
            it for it in self.active_items
            if it.get("page") and not it["page"].is_closed() and it.get("task") and not it["task"].done()
        ]
        if len(self.pending_items) + len(self.active_items) < AUTO_MANUAL_RETRY_MAX_PENDING:
            return True
        if self.pending_items:
            victim = sorted(self.pending_items, key=lambda x: float(x.get("created_at") or 0.0))[0]
            try:
                self.pending_items.remove(victim)
            except ValueError:
                pass
            task = victim.get("task")
            if task and not task.done():
                task.cancel()
            self._push_result(victim, make_attempt(STATUS_MANUAL, "auto_retry_overflow_closed"))
            await close_page_quietly(victim.get("page"))
            return len(self.pending_items) + len(self.active_items) < AUTO_MANUAL_RETRY_MAX_PENDING
        return False

    async def schedule(
        self,
        ctx: Any,
        page: Any,
        dest: Path,
        stage: str,
        reason: str,
        ref: dict[str, Any],
        *,
        main_pdf_path: Optional[Path] = None,
    ) -> dict[str, Any]:
        if not page or page.is_closed():
            attempt = make_attempt(STATUS_MANUAL, reason)
            attempt["auto_retry_dropped"] = "page_closed"
            return attempt

        if not await self._enforce_capacity():
            await close_page_quietly(page)
            attempt = make_attempt(STATUS_MANUAL, reason)
            attempt["auto_retry_dropped"] = "queue_full"
            return attempt

        now = time.monotonic()
        wait_ms = self.retry_wait_ms
        if (
            stage == "main_pdf"
            and (ref.get("publisher") or "") == "elsevier"
            and is_transient_auto_manual_reason(reason)
        ):
            wait_ms = min(wait_ms, ELSEVIER_DEFERRED_CLICK_INTERVAL_MS) if wait_ms > 0 else 0

        item: dict[str, Any] = {
            "page": page,
            "dest": dest,
            "main_pdf_path": main_pdf_path,
            "stage": stage,
            "reason": reason,
            "ref": dict(ref),
            "due_at": now + (wait_ms / 1000.0),
            "created_at": now,
            "url": getattr(page, "url", "") or "",
            "wait_ms": wait_ms,
        }
        item["timeout_ms"] = auto_manual_retry_timeout_ms(item)
        self.pending_items.append(item)
        task = asyncio.create_task(self._worker(ctx, item))
        item["task"] = task
        self.tasks.add(task)
        self._emit(
            stage,
            "auto_manual_retry_scheduled",
            STATUS_MANUAL,
            item["url"],
            f"{reason} max_attempts={self.max_attempts_for_item(item)}",
            ref=ref,
        )
        attempt = make_attempt(STATUS_MANUAL, reason)
        attempt["auto_retry_scheduled"] = True
        return attempt

    async def _elsevier_reclicks(
        self,
        page: Any,
        ctx: Any,
        dest: Path,
        stage: str,
        reason: str,
        ref: dict[str, Any],
    ) -> Optional[dict[str, Any]]:
        if (
            stage != "main_pdf"
            or (ref.get("publisher") or "") != "elsevier"
            or not is_transient_auto_manual_reason(reason)
            or not is_elsevier_article_surface(getattr(page, "url", "") or "")
        ):
            return None

        start = time.monotonic()
        deadline = start + (ELSEVIER_DEFERRED_CLICK_TIMEOUT_MS / 1000.0)
        interval_s = max(0.1, ELSEVIER_DEFERRED_CLICK_INTERVAL_MS / 1000.0)
        last_attempt = make_attempt(STATUS_FAILED, "elsevier_deferred_click_not_run")

        for attempt_no in range(1, ELSEVIER_DEFERRED_CLICK_ATTEMPTS + 1):
            target_at = start + ((attempt_no - 1) * interval_s)
            wait_s = min(max(0.0, target_at - time.monotonic()), max(0.0, deadline - time.monotonic()))
            if wait_s > 0:
                await page.wait_for_timeout(int(wait_s * 1000))
            if time.monotonic() >= deadline or page.is_closed():
                break

            barrier = await inspect_access_barrier(page, stage=stage, cfg=self.run_ctx.config)
            if barrier:
                return make_attempt(STATUS_MANUAL, barrier["reason"])

            sel, _ = await find_elsevier_pdf_selector(page)
            if not sel:
                last_attempt = make_attempt(STATUS_FAILED, "elsevier_pdf_button_not_ready")
                continue

            known_pages = set(ctx.pages)
            locator = page.locator(sel).first
            await locator.click(timeout=2_000)
            popup = await wait_for_elsevier_popup_after_click(ctx, known_pages, stage, sel, locator)
            if popup is None:
                last_attempt = make_attempt(STATUS_FAILED, "elsevier_popup_not_captured")
                continue

            try:
                settle_reason = await wait_for_elsevier_popup_surface_ready(
                    popup,
                    stage,
                    auto_mode=self.run_ctx.run_config.auto_mode,
                    cfg=self.run_ctx.config,
                )
                if settle_reason in ELSEVIER_TRANSIENT_POPUP_REASONS:
                    last_attempt = make_attempt(STATUS_MANUAL, settle_reason)
                    continue

                popup_url = getattr(popup, "url", "") or ""
                if is_probable_pdf_source_url(popup_url):
                    direct_attempt = await try_direct_pdf(
                        popup,
                        ctx,
                        popup_url,
                        dest,
                        stage=stage,
                        allow_navigation=True,
                        close_other_pages=False,
                        cfg=self.run_ctx.config,
                        auto_mode=True,
                        event_bus=self.run_ctx.event_bus,
                        ref=ref,
                    )
                    if direct_attempt["state"] != STATUS_FAILED:
                        return direct_attempt

                viewer_attempt = await fetch_pdf_from_viewer(
                    popup,
                    ctx,
                    dest,
                    stage,
                    cfg=self.run_ctx.config,
                    event_bus=self.run_ctx.event_bus,
                    ref=ref,
                )
                if viewer_attempt["state"] != STATUS_FAILED:
                    return viewer_attempt
                last_attempt = viewer_attempt
            finally:
                await close_page_quietly(popup)

        return last_attempt

    async def retry_page_once(
        self,
        page: Any,
        ctx: Any,
        dest: Path,
        stage: str,
        reason: str,
        ref: dict[str, Any],
        *,
        main_pdf_path: Optional[Path] = None,
    ) -> dict[str, Any]:
        if page.is_closed():
            return make_attempt(STATUS_FAILED, "auto_manual_page_closed")

        barrier = await inspect_access_barrier(page, stage=stage, cfg=self.run_ctx.config)
        if barrier:
            return make_attempt(STATUS_MANUAL, barrier["reason"])

        elsevier_attempt = await self._elsevier_reclicks(page, ctx, dest, stage, reason, ref)
        if elsevier_attempt is not None:
            return elsevier_attempt

        viewer_attempt = await fetch_pdf_from_viewer(
            page,
            ctx,
            dest,
            stage,
            main_pdf_path=main_pdf_path,
            cfg=self.run_ctx.config,
            event_bus=self.run_ctx.event_bus,
            ref=ref,
        )
        if viewer_attempt["state"] != STATUS_FAILED:
            return viewer_attempt

        cur_url = getattr(page, "url", "") or ""
        if cur_url and cur_url != "about:blank":
            direct_attempt = await try_direct_pdf(
                page,
                ctx,
                cur_url,
                dest,
                stage=stage,
                allow_navigation=True,
                close_other_pages=False,
                main_pdf_path=main_pdf_path,
                cfg=self.run_ctx.config,
                auto_mode=True,
                event_bus=self.run_ctx.event_bus,
                ref=ref,
            )
            if direct_attempt["state"] != STATUS_FAILED:
                return direct_attempt

        return make_attempt(STATUS_FAILED, "auto_retry_no_pdf")

    async def run_item(self, ctx: Any, item: dict[str, Any]) -> dict[str, Any]:
        """Execute retry attempts for one item (P1 FIX: honors ``max_attempts = 3`` for transient reasons)."""
        page = item.get("page")
        stage = item.get("stage") or "main_pdf"
        reason = item.get("reason") or "manual_pending"
        dest = Path(item["dest"])
        main_pdf_path = item.get("main_pdf_path")
        ref = item.get("ref") or {}

        try:
            if not page or page.is_closed():
                return make_attempt(STATUS_FAILED, "auto_manual_page_closed")

            max_attempts = self.max_attempts_for_item(item)
            attempt = make_attempt(STATUS_MANUAL, reason)
            attempt_reason = reason

            for attempt_no in range(1, max_attempts + 1):
                if attempt_no > 1:
                    self._emit(
                        stage,
                        "auto_manual_retry_rewait",
                        "start",
                        getattr(page, "url", ""),
                        f"attempt={attempt_no}/{max_attempts} reason={attempt_reason}",
                        ref=ref,
                    )
                    if self.transient_rewait_ms > 0:
                        await asyncio.sleep(self.transient_rewait_ms / 1000.0)

                attempt = await self.retry_page_once(
                    page,
                    ctx,
                    dest,
                    stage,
                    attempt_reason,
                    ref,
                    main_pdf_path=main_pdf_path,
                )
                self._emit(
                    stage,
                    "auto_manual_retry_complete",
                    attempt["state"],
                    getattr(page, "url", "") if not page.is_closed() else "",
                    f"{attempt.get('reason', '')} attempt={attempt_no}/{max_attempts}",
                    ref=ref,
                )
                attempt_reason = attempt.get("reason") or attempt_reason
                if attempt.get("state") == STATUS_DOWNLOADED:
                    return attempt
                if attempt.get("state") != STATUS_MANUAL:
                    retryable_failed = (
                        attempt.get("state") == STATUS_FAILED
                        and attempt_reason in {"auto_retry_no_pdf", "auto_retry_exception", "elsevier_popup_not_captured"}
                        and is_transient_auto_manual_reason(reason)
                        and attempt_no < max_attempts
                        and not page.is_closed()
                    )
                    if retryable_failed:
                        continue
                    return attempt
                if not is_transient_auto_manual_reason(attempt_reason):
                    return attempt

            return attempt
        finally:
            await close_page_quietly(page)

    async def _worker(self, ctx: Any, item: dict[str, Any]) -> None:
        page = item.get("page")
        stage = item.get("stage") or "main_pdf"
        ref = item.get("ref") or {}
        timeout_ms = int(item.get("timeout_ms") or auto_manual_retry_timeout_ms(item))
        attempt = make_attempt(STATUS_MANUAL, "auto_retry_not_run")
        try:
            delay = max(0.0, float(item.get("due_at") or 0.0) - time.monotonic())
            if delay:
                await asyncio.sleep(delay)

            try:
                self.pending_items.remove(item)
            except ValueError:
                pass
            self.active_items.append(item)

            async with self._get_sem():
                attempt = await asyncio.wait_for(
                    self.run_item(ctx, item),
                    timeout=timeout_ms / 1000.0,
                )
        except asyncio.CancelledError:
            attempt = make_attempt(STATUS_MANUAL, "auto_retry_cancelled")
            raise
        except asyncio.TimeoutError:
            attempt = make_attempt(STATUS_MANUAL, f"auto_retry_timeout_{timeout_ms // 1000}s")
        except Exception as exc:
            if is_session_closed_error(exc):
                attempt = make_attempt(STATUS_FAILED, "session_closed")
            else:
                attempt = make_attempt(STATUS_FAILED, "auto_retry_exception")
        finally:
            self._push_result(item, attempt)
            for bucket in (self.pending_items, self.active_items):
                try:
                    bucket.remove(item)
                except ValueError:
                    pass
            await close_page_quietly(page)

    def _collect_tasks(self) -> None:
        done = {t for t in self.tasks if t.done()}
        self.tasks.difference_update(done)
        for t in done:
            try:
                t.result()
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

    def materialize_results(self, report: list[dict[str, Any]]) -> list[dict[str, Any]]:
        self._collect_tasks()
        batch = list(self.results)
        self.results.clear()
        materialized: list[dict[str, Any]] = []
        verified_no_si = self._verified_no_si_dois()

        for result in batch:
            ref = result.get("ref") or {}
            if not ref.get("id"):
                continue
            stage = result.get("stage") or "main_pdf"
            original_reason = result.get("reason") or "manual_pending"
            attempt = result.get("attempt") or make_attempt(STATUS_FAILED, "auto_retry_missing_result")

            row = next((r for r in report if int(r.get("id") or 0) == int(ref["id"])), None)
            if row is None:
                continue

            row["retry_count"] = int(row.get("retry_count") or 0) + 1
            status_key = "pdf_status" if stage == "main_pdf" else "si_status"
            history_key = "pdf_history" if stage == "main_pdf" else "si_history"

            if attempt.get("state") == STATUS_DOWNLOADED:
                row[status_key] = f"downloaded ({attempt.get('size_kb') or 0} KB)"
                if stage == "main_pdf" and attempt.get("path"):
                    row["main_path"] = str(attempt["path"])
                if stage == "main_pdf" and (ref.get("doi") or "").lower() in verified_no_si:
                    si_st = row.get("si_status") or ""
                    if "manual_pending" in si_st or si_st in ("", "not_attempted", "skipped"):
                        row["si_status"] = "not_applicable (verified_no_si)"
                        row["si_history"] = append_history_text(row.get("si_history", ""), row["si_status"])
            else:
                cur_st = row.get(status_key) or ""
                if any(tok in cur_st for tok in ("downloaded", "already_exists", "non_pdf_asset_saved")):
                    continue
                retry_state = attempt.get("state") or STATUS_FAILED
                retry_reason = attempt.get("reason") or "unknown"
                row[status_key] = f"manual_pending ({original_reason}; auto_retry={retry_state}:{retry_reason})"
            row[history_key] = append_history_text(row.get(history_key, ""), row[status_key])
            materialized.append({"ref": ref, "stage": stage, "attempt": attempt, "row": row})

        return materialized

    async def drain(
        self,
        ctx: Any,
        report: Optional[list[dict[str, Any]]] = None,
        *,
        wait: bool = False,
        timeout_ms: Optional[int] = None,
        followup_fn: Optional[Callable[[list[dict[str, Any]]], Awaitable[None]]] = None,
    ) -> list[dict[str, Any]]:
        if wait:
            pending_tasks = {t for t in self.tasks if not t.done()}
            if pending_tasks:
                eff_timeout_ms = timeout_ms if timeout_ms is not None else AUTO_MANUAL_FINAL_DRAIN_TIMEOUT_MS
                _, still_pending = await asyncio.wait(pending_tasks, timeout=eff_timeout_ms / 1000.0)
                if still_pending:
                    for t in still_pending:
                        t.cancel()
                    await asyncio.wait(still_pending, timeout=5.0)
        self._collect_tasks()
        if report is not None:
            mat = self.materialize_results(report)
            if mat and followup_fn is not None:
                await followup_fn(mat)
            return mat
        return []

    async def cancel_all(self, reason: str, report: Optional[list[dict[str, Any]]] = None) -> None:
        for item in list(self.pending_items):
            try:
                self.pending_items.remove(item)
            except ValueError:
                pass
            self._push_result(item, make_attempt(STATUS_MANUAL, f"auto_retry_cancelled:{reason[:60]}"))
            await close_page_quietly(item.get("page"))

        pending_tasks = {t for t in self.tasks if not t.done()}
        if pending_tasks:
            for t in pending_tasks:
                t.cancel()
            await asyncio.wait(pending_tasks, timeout=5.0)
        self._collect_tasks()
        if report is not None:
            self.materialize_results(report)


class AutoAssetDownloadManager:
    """Background binary SI asset downloader using Clash-bypassed ``httpx`` + atomic ``.part``."""

    def __init__(self, run_ctx: RunContext) -> None:
        self.run_ctx = run_ctx
        self.tasks: set[asyncio.Task[Any]] = set()
        self.results: list[dict[str, Any]] = []
        self._sem: Optional[asyncio.Semaphore] = None

    def _get_sem(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(AUTO_ASSET_DOWNLOAD_MAX_CONCURRENT)
        return self._sem

    async def _run_item(self, item: dict[str, Any]) -> dict[str, Any]:
        url = item["url"]
        dest = Path(item["dest"])
        ext = item.get("ext") or dest.suffix or ".bin"
        timeout_ms = int(item.get("timeout_ms") or ASSET_HTTPX_TIMEOUT_MS)
        main_pdf_path = item.get("main_pdf_path")

        attempt = await download_asset_via_httpx(
            url,
            dest,
            ext,
            timeout_ms=timeout_ms,
            cfg=self.run_ctx.config,
            main_pdf_path=main_pdf_path,
        )
        if attempt["state"] == STATUS_DOWNLOADED:
            return attempt

        fallback_timeout = int(item.get("fallback_timeout_ms") or ASSET_URLLIB_TIMEOUT_MS)
        return await asyncio.to_thread(
            download_asset_via_urllib,
            url,
            dest,
            ext,
            fallback_timeout,
            cfg=self.run_ctx.config,
            main_pdf_path=main_pdf_path,
        )

    async def _worker(self, item: dict[str, Any]) -> None:
        attempt = make_attempt(STATUS_FAILED, "auto_asset_not_run")
        try:
            async with self._get_sem():
                attempt = await self._run_item(item)
        except asyncio.CancelledError:
            attempt = make_attempt(STATUS_MANUAL, "auto_asset_cancelled")
            raise
        except Exception as exc:
            attempt = make_attempt(STATUS_FAILED, "auto_asset_exception", error=str(exc)[:160])
        finally:
            if not item.get("result_pushed"):
                item["result_pushed"] = True
                self.results.append(
                    {
                        "ref": dict(item.get("ref") or {}),
                        "stage": item.get("stage") or "si",
                        "url": item.get("url") or "",
                        "dest": str(item.get("dest") or ""),
                        "attempt": dict(attempt),
                    }
                )

    async def schedule(
        self,
        url: str,
        dest_base: Path,
        stage: str,
        ref: dict[str, Any],
        *,
        main_pdf_path: Optional[Path] = None,
    ) -> dict[str, Any]:
        live_tasks = {t for t in self.tasks if not t.done()}
        if len(live_tasks) >= AUTO_ASSET_DOWNLOAD_MAX_PENDING:
            return make_attempt(STATUS_FAILED, "auto_asset_queue_full")

        ext = url_asset_extension(url) or ".bin"
        if not ext.startswith("."):
            ext = f".{ext}"
        item = {
            "url": url,
            "dest": dest_base.with_name(f"{dest_base.name}{ext}"),
            "ext": ext,
            "stage": stage,
            "ref": dict(ref),
            "main_pdf_path": main_pdf_path,
            "timeout_ms": max(DL_TIMEOUT_MS, ASSET_HTTPX_TIMEOUT_MS),
            "fallback_timeout_ms": ASSET_URLLIB_TIMEOUT_MS,
        }
        task = asyncio.create_task(self._worker(item))
        self.tasks.add(task)
        return make_attempt(STATUS_MANUAL, "auto_asset_scheduled", auto_asset_scheduled=True)

    def _collect_tasks(self) -> None:
        done = {t for t in self.tasks if t.done()}
        self.tasks.difference_update(done)
        for t in done:
            try:
                t.result()
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

    def materialize_results(self, report: list[dict[str, Any]]) -> None:
        self._collect_tasks()
        batch = list(self.results)
        self.results.clear()
        for result in batch:
            ref = result.get("ref") or {}
            if not ref.get("id"):
                continue
            stage = result.get("stage") or "si"
            attempt = result.get("attempt") or make_attempt(STATUS_FAILED, "auto_asset_missing_result")
            status_key = "pdf_status" if stage == "main_pdf" else "si_status"
            history_key = "pdf_history" if stage == "main_pdf" else "si_history"
            row = next((r for r in report if int(r.get("id") or 0) == int(ref["id"])), None)
            if row is None:
                continue
            cur = row.get(status_key) or ""
            if any(tok in cur for tok in ("downloaded", "already_exists", "non_pdf_asset_saved")):
                continue
            if attempt.get("state") == STATUS_DOWNLOADED:
                if attempt.get("reason") == "non_pdf_asset_saved":
                    row[status_key] = f"non_pdf_asset_saved ({attempt.get('asset_ext', '')}, {attempt.get('size_kb') or 0} KB)"
                else:
                    row[status_key] = f"downloaded ({attempt.get('size_kb') or 0} KB)"
            else:
                row[status_key] = f"failed (auto_asset:{attempt.get('reason') or 'unknown'})"
            row[history_key] = append_history_text(row.get(history_key, ""), row[status_key])

    async def drain(self, report: Optional[list[dict[str, Any]]] = None, *, wait: bool = False) -> None:
        if wait:
            pending = {t for t in self.tasks if not t.done()}
            if pending:
                _, still_pending = await asyncio.wait(pending, timeout=AUTO_ASSET_FINAL_DRAIN_TIMEOUT_MS / 1000.0)
                if still_pending:
                    for t in still_pending:
                        t.cancel()
                    await asyncio.wait(still_pending, timeout=5.0)
        self._collect_tasks()
        if report is not None:
            self.materialize_results(report)

    async def cancel_all(self, reason: str, report: Optional[list[dict[str, Any]]] = None) -> None:
        pending = {t for t in self.tasks if not t.done()}
        if pending:
            for t in pending:
                t.cancel()
            await asyncio.wait(pending, timeout=5.0)
        self._collect_tasks()
        if report is not None:
            self.materialize_results(report)


__all__ = [
    "AUTO_ASSET_DOWNLOAD_MAX_CONCURRENT",
    "AUTO_ASSET_DOWNLOAD_MAX_PENDING",
    "AUTO_ASSET_FINAL_DRAIN_TIMEOUT_MS",
    "AUTO_MANUAL_FINAL_DRAIN_TIMEOUT_MS",
    "AUTO_MANUAL_RETRY_MAX_CONCURRENT",
    "AUTO_MANUAL_RETRY_MAX_PENDING",
    "AUTO_MANUAL_RETRY_TIMEOUT_MS",
    "AUTO_MANUAL_RETRY_WAIT_MS",
    "AUTO_MANUAL_TRANSIENT_ATTEMPTS",
    "AUTO_MANUAL_TRANSIENT_RETRY_WAIT_MS",
    "AutoAssetDownloadManager",
    "AutoManualRetryManager",
    "auto_manual_retry_timeout_ms",
    "is_transient_auto_manual_reason",
    "row_needs_si_after_main_retry",
]
