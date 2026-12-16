"""HITL InteractionChannel protocol (CLI / Auto / GUI) and ManualQueueManager."""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any, Awaitable, Callable, Optional, Protocol, runtime_checkable

from ref_downloader.browser.barriers import inspect_access_barrier
from ref_downloader.browser.capture import (
    close_page_quietly,
    fetch_pdf_from_viewer,
    inspect_pdf_surface,
    make_attempt,
    try_browser_pdf_navigation_candidate,
    try_direct_pdf,
)
from ref_downloader.models import RunContext
from ref_downloader.publishers.generic import (
    collect_candidate_urls,
    prioritized_browser_navigation_candidates,
)
from ref_downloader.publishers.urls import direct_pdf_url, lower_unquoted
from ref_downloader.state import (
    STATUS_ALREADY_EXISTS,
    STATUS_DOWNLOADED,
    STATUS_MANUAL,
    append_history_text,
)

MANUAL_QUEUE_LIMIT_DEFAULT = 3
MANUAL_QUEUE_LIMIT_BY_PUBLISHER: dict[str, int] = {
    "elsevier": 1,
}
MANUAL_RESUME_WAIT_MS_DEFAULT = 4_000
MANUAL_RESUME_WAIT_MS_BY_PUBLISHER: dict[str, int] = {
    "elsevier": 12_000,
}
ELSEVIER_HOT_WINDOW_SECONDS = 480
ELSEVIER_HOT_AUTO_RETRY_REASONS: frozenset[str] = frozenset(
    {
        "elsevier_crasolve_shell",
        "viewer_capture_failed",
        "elsevier_pdf_security_verification",
    }
)


@runtime_checkable
class InteractionChannel(Protocol):
    """Decouples CLI input(), Auto no-op, and GUI HITL Future resolution."""

    async def prompt_browser_ready(self, message: str) -> bool:
        ...

    async def prompt_manual_queue(
        self,
        items: list[dict[str, Any]],
        *,
        hot_elsevier: bool = False,
        force: bool = False,
        trigger: str = "",
    ) -> str:
        """Return ``'retry'`` or ``'skip'``."""
        ...

    async def prompt_sso_login(self, publisher: str, url: str) -> str:
        """Return ``'continue'`` or ``'skip'``."""
        ...


class CLIInteractionChannel:
    """Interactive terminal channel wrapping ``asyncio.to_thread(input, ...)``."""

    async def prompt_browser_ready(self, message: str) -> bool:
        print(f"\n{'='*60}")
        print(f"  {message}")
        print(f"{'='*60}")
        try:
            await asyncio.to_thread(input, "  Press Enter to continue...")
            return True
        except (EOFError, KeyboardInterrupt):
            return False

    async def prompt_manual_queue(
        self,
        items: list[dict[str, Any]],
        *,
        hot_elsevier: bool = False,
        force: bool = False,
        trigger: str = "",
    ) -> str:
        print(f"\n{'='*60}")
        if force:
            print(f"  {len(items)} refs still need manual attention:")
        elif hot_elsevier:
            print(f"  {len(items)} manual refs ready for hot-session retry:")
        else:
            print(f"  {len(items)} manual refs queued:")
        if trigger:
            print(f"  Trigger: {trigger}")
        print(f"{'='*60}")
        for item in items:
            print(f"  [{int(item.get('id') or 0):02d}] {item.get('label', '')}")
            print(f"       stage={item.get('stage', '')}  reason={item.get('reason', '')}")
            print(f"       url: {str(item.get('url', ''))[:100]}")
        print()
        try:
            ans = await asyncio.to_thread(input, "  Ready? (Enter=retry / skip=defer): ")
        except (EOFError, KeyboardInterrupt):
            return "skip"
        if ans.strip().lower() in ("skip", "s", "q", "quit", "exit"):
            return "skip"
        return "retry"

    async def prompt_sso_login(self, publisher: str, url: str) -> str:
        print(f"\n{'='*60}")
        print(f"  SSO / Institutional login required for [{publisher}]")
        print(f"  URL: {url}")
        print(f"{'='*60}")
        try:
            ans = await asyncio.to_thread(
                input,
                "  Complete login in the open browser, then press Enter (or type 'skip'): ",
            )
        except (EOFError, KeyboardInterrupt):
            return "skip"
        if ans.strip().lower() in ("skip", "s", "q", "quit", "exit"):
            return "skip"
        return "continue"


class AutoInteractionChannel:
    """Non-blocking channel for ``--auto`` runs."""

    async def prompt_browser_ready(self, message: str) -> bool:
        return True

    async def prompt_manual_queue(
        self,
        items: list[dict[str, Any]],
        *,
        hot_elsevier: bool = False,
        force: bool = False,
        trigger: str = "",
    ) -> str:
        return "skip"

    async def prompt_sso_login(self, publisher: str, url: str) -> str:
        return "skip"


class GUIInteractionChannel:
    """Async channel emitting ``hitl_required`` events and awaiting ``asyncio.Future`` resolution."""

    def __init__(self, event_bus: Any = None) -> None:
        self.event_bus = event_bus
        self._pending: dict[str, asyncio.Future[str]] = {}
        self._payloads: dict[str, dict[str, Any]] = {}

    def pending_requests(self) -> list[str]:
        return [rid for rid, fut in self._pending.items() if not fut.done()]

    def pending_details(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for rid, fut in self._pending.items():
            if not fut.done():
                detail = self._payloads.get(rid)
                if detail is not None:
                    out.append(dict(detail))
                else:
                    out.append({"request_id": rid, "hitl_kind": "manual_queue", "message": "Action required"})
        return out

    def resolve(self, request_id: str, action: str) -> bool:
        fut = self._pending.pop(request_id, None)
        self._payloads.pop(request_id, None)
        if fut is None or fut.done():
            return False
        loop = fut.get_loop()
        if loop.is_closed():
            return False
        loop.call_soon_threadsafe(fut.set_result, action)
        if self.event_bus is not None:
            self.event_bus.emit(
                "hitl",
                "hitl_resolved",
                action,
                detail=f"request_id={request_id}",
                extra={"request_id": request_id, "decision": action},
            )
        return True

    def cancel_all(self, default_action: str = "skip") -> None:
        for request_id, fut in list(self._pending.items()):
            self._pending.pop(request_id, None)
            self._payloads.pop(request_id, None)
            if not fut.done():
                try:
                    fut.get_loop().call_soon_threadsafe(fut.set_result, default_action)
                except RuntimeError:
                    pass

    async def _await_hitl(self, kind: str, payload: dict[str, Any], default: str) -> str:
        loop = asyncio.get_running_loop()
        request_id = uuid.uuid4().hex[:12]
        fut: asyncio.Future[str] = loop.create_future()
        self._pending[request_id] = fut
        detail_obj = {
            "request_id": request_id,
            "hitl_kind": kind,
            **payload,
        }
        self._payloads[request_id] = detail_obj
        if self.event_bus is not None:
            self.event_bus.emit(
                "hitl",
                "hitl_required",
                kind,
                url=str(payload.get("url") or ""),
                detail=str(payload.get("message") or kind),
                extra=detail_obj,
            )
        try:
            return await fut
        except asyncio.CancelledError:
            return default
        finally:
            self._pending.pop(request_id, None)
            self._payloads.pop(request_id, None)

    async def prompt_browser_ready(self, message: str) -> bool:
        res = await self._await_hitl("browser_ready", {"message": message}, "continue")
        return res.strip().lower() not in ("skip", "cancel", "no", "false", "stop", "abort")

    async def prompt_manual_queue(
        self,
        items: list[dict[str, Any]],
        *,
        hot_elsevier: bool = False,
        force: bool = False,
        trigger: str = "",
    ) -> str:
        serializable_items = [
            {
                "id": item.get("id"),
                "label": item.get("label"),
                "doi": item.get("doi"),
                "publisher": item.get("publisher"),
                "stage": item.get("stage"),
                "reason": item.get("reason"),
                "url": item.get("url"),
            }
            for item in items
        ]
        res = await self._await_hitl(
            "manual_queue",
            {
                "items": serializable_items,
                "hot_elsevier": hot_elsevier,
                "force": force,
                "trigger": trigger,
                "message": f"{len(serializable_items)} reference(s) require manual attention",
            },
            "skip",
        )
        return "skip" if res.strip().lower() in ("skip", "defer", "cancel", "stop", "abort") else "retry"

    async def prompt_sso_login(self, publisher: str, url: str) -> str:
        res = await self._await_hitl(
            "sso_login",
            {
                "publisher": publisher,
                "url": url,
                "message": f"Institutional login required for {publisher}",
            },
            "skip",
        )
        return "skip" if res.strip().lower() in ("skip", "defer", "cancel", "stop", "abort") else "continue"


async def bring_page_to_front(run_ctx: RunContext, ref_id: int) -> bool:
    """Bring the active or manual Playwright page for *ref_id* to the foreground."""
    buckets = (
        run_ctx.manual_pages,
        run_ctx.active_main_pages,
        run_ctx.manual_retry_pages,
    )
    for bucket in buckets:
        for item in bucket:
            if int(item.get("id") or 0) == int(ref_id):
                page = item.get("page")
                if page is not None and not page.is_closed():
                    try:
                        await page.bring_to_front()
                        return True
                    except Exception:
                        return False

    auto_mgr = run_ctx.auto_manual_manager
    if auto_mgr is not None:
        for item in list(getattr(auto_mgr, "pending_items", [])) + list(getattr(auto_mgr, "active_items", [])):
            ref = item.get("ref") or {}
            if int(ref.get("id") or 0) == int(ref_id):
                page = item.get("page")
                if page is not None and not page.is_closed():
                    try:
                        await page.bring_to_front()
                        return True
                    except Exception:
                        return False
    return False


def manual_item_resume_priority(item: dict[str, Any]) -> tuple[int, int]:
    stage = item.get("stage") or ""
    reason = item.get("reason") or ""
    url = lower_unquoted(item.get("url") or "")
    score = 0
    if stage == "main_pdf":
        score += 5
    if reason == "viewer_capture_failed":
        score += 4
    if "main.pdf" in url:
        score += 4
    if "/pdfft" in url or "/doi/pdf" in url or "pdfdirect" in url:
        score += 3
    if reason == "elsevier_crasolve_shell":
        score += 2
    return (-score, len(url))


class ManualQueueManager:
    """Manages interactive HITL manual pages bound strictly to a ``RunContext``."""

    def __init__(self, run_ctx: RunContext, channel: Optional[InteractionChannel] = None) -> None:
        self.run_ctx = run_ctx
        self.channel: InteractionChannel = channel or (
            AutoInteractionChannel() if run_ctx.run_config.auto_mode else CLIInteractionChannel()
        )
        self.manual_deferred: bool = False

    def _emit(self, stage: str, action: str, result: str, url: str = "", detail: str = "", ref: Optional[dict[str, Any]] = None) -> None:
        if self.run_ctx.event_bus is not None:
            self.run_ctx.event_bus.emit(stage, action, result, url=url, detail=detail, ref=ref)

    def mark_elsevier_hot(self, reason: str) -> None:
        self.run_ctx.elsevier_hot_until = time.monotonic() + ELSEVIER_HOT_WINDOW_SECONDS
        self.run_ctx.elsevier_hot_reason = reason
        self._emit("elsevier_session", "heat", "active", detail=f"{reason} ttl_s={ELSEVIER_HOT_WINDOW_SECONDS}")

    def elsevier_session_is_hot(self) -> bool:
        return time.monotonic() < float(self.run_ctx.elsevier_hot_until or 0.0)

    def should_auto_retry_elsevier_queue(self, items: list[dict[str, Any]], auto_retried_ids: set[int]) -> bool:
        if not items or not self.elsevier_session_is_hot():
            return False
        for item in items:
            if (item.get("publisher") or "") != "elsevier":
                return False
            if item.get("id") in auto_retried_ids:
                return False
            if (item.get("reason") or "") not in ELSEVIER_HOT_AUTO_RETRY_REASONS:
                return False
        return True

    def clean_pages(self) -> list[dict[str, Any]]:
        self.run_ctx.manual_pages = [
            item for item in self.run_ctx.manual_pages
            if item.get("page") and not item["page"].is_closed()
        ]
        self.run_ctx.manual_retry_pages = [
            item for item in self.run_ctx.manual_retry_pages
            if item.get("page") and not item["page"].is_closed()
        ]
        self.run_ctx.active_main_pages = [
            item for item in self.run_ctx.active_main_pages
            if item.get("page") and not item["page"].is_closed()
        ]
        if not self.run_ctx.manual_pages:
            self.manual_deferred = False
        return self.run_ctx.manual_pages

    def preserved_pages(self) -> list[Any]:
        pages: list[Any] = []
        for bucket in (
            self.run_ctx.manual_pages,
            self.run_ctx.manual_retry_pages,
            self.run_ctx.active_main_pages,
        ):
            for item in bucket:
                page = item.get("page")
                if page and not page.is_closed() and page not in pages:
                    pages.append(page)
        auto_mgr = self.run_ctx.auto_manual_manager
        if auto_mgr is not None:
            for item in list(getattr(auto_mgr, "pending_items", [])) + list(getattr(auto_mgr, "active_items", [])):
                page = item.get("page")
                if page and not page.is_closed() and page not in pages:
                    pages.append(page)
        return pages

    def queue_limit(self) -> int:
        live = self.clean_pages()
        limit = MANUAL_QUEUE_LIMIT_DEFAULT
        for item in live:
            pub = item.get("publisher") or ""
            limit = min(limit, MANUAL_QUEUE_LIMIT_BY_PUBLISHER.get(pub, MANUAL_QUEUE_LIMIT_DEFAULT))
        return limit

    def preserve_page(self, page: Any, ref: dict[str, Any], stage: str, reason: str) -> None:
        if self.run_ctx.run_config.auto_mode:
            return
        url = getattr(page, "url", "") or ""
        for item in self.run_ctx.manual_pages:
            if item.get("page") is page:
                item.update(
                    {
                        "stage": stage,
                        "reason": reason,
                        "id": ref.get("id"),
                        "label": ref.get("label"),
                        "doi": ref.get("doi"),
                        "publisher": ref.get("publisher"),
                        "url": url,
                    }
                )
                self._emit(stage, "preserve_manual_page", STATUS_MANUAL, url=url, detail=reason, ref=ref)
                return

        self.run_ctx.manual_pages.append(
            {
                "page": page,
                "stage": stage,
                "reason": reason,
                "id": ref.get("id"),
                "label": ref.get("label"),
                "doi": ref.get("doi"),
                "publisher": ref.get("publisher"),
                "url": url,
            }
        )
        self._emit(stage, "preserve_manual_page", STATUS_MANUAL, url=url, detail=reason, ref=ref)

    def clear(self, reason: str = "") -> None:
        dropped = len(self.run_ctx.manual_pages)
        self.run_ctx.manual_pages.clear()
        self.run_ctx.manual_retry_pages.clear()
        self.manual_deferred = False
        if dropped:
            self._emit("manual_queue", "cleared", "ok", detail=f"{reason} dropped={dropped}")

    async def _wait_for_resume_ready(self, page: Any, publisher: str, stage: str, reason: str) -> dict[str, Any]:
        budget_ms = MANUAL_RESUME_WAIT_MS_BY_PUBLISHER.get(publisher or "", MANUAL_RESUME_WAIT_MS_DEFAULT)
        deadline = time.monotonic() + (budget_ms / 1000.0)
        last_barrier = None
        last_surface: dict[str, Any] = {"viewerish": False, "anchor_pdf_urls": [], "has_download_control": False}
        last_title = ""

        while True:
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=1_500)
            except Exception:
                pass
            try:
                last_title = (await page.title()).strip()
            except Exception:
                last_title = ""
            try:
                last_barrier = await inspect_access_barrier(page, stage=stage, cfg=self.run_ctx.config)
            except Exception:
                last_barrier = None
            try:
                last_surface = await inspect_pdf_surface(page)
            except Exception:
                last_surface = {"viewerish": False, "anchor_pdf_urls": [], "has_download_control": False}

            url_lower = lower_unquoted(getattr(page, "url", "") or "")
            title_lower = last_title.lower()
            loading_title = (not last_title) or ("请稍候" in last_title) or ("请稍后" in last_title) or title_lower in ("loading", "loading...")
            elsevier_pdf_route = publisher == "elsevier" and (
                "pdf.sciencedirectassets.com" in url_lower or "/pdfft" in url_lower or "main.pdf" in url_lower
            )

            ready = False
            if not last_barrier:
                if last_surface.get("viewerish") or last_surface.get("anchor_pdf_urls") or last_surface.get("has_download_control"):
                    ready = True
                elif elsevier_pdf_route and not loading_title:
                    ready = True

            if ready or time.monotonic() >= deadline:
                return {"barrier": last_barrier, "surface": last_surface, "title": last_title, "timed_out": not ready}
            await page.wait_for_timeout(500)

    async def resume_ref_from_manual_pages(
        self,
        ctx: Any,
        ref: dict[str, Any],
        pdf_dest: Any,
        manual_items: list[dict[str, Any]],
        redownload_fn: Callable[[Any, dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> Optional[dict[str, Any]]:
        main_items = [item for item in manual_items if item.get("stage") == "main_pdf"]
        if not main_items or pdf_dest.exists():
            return None

        primary_reason = ""
        seen_pages: set[int] = set()
        ordered_items: list[dict[str, Any]] = []
        for item in sorted(main_items, key=manual_item_resume_priority):
            page = item.get("page")
            if not page or page.is_closed() or id(page) in seen_pages:
                continue
            seen_pages.add(id(page))
            ordered_items.append(item)

        for item in ordered_items:
            page = item["page"]
            try:
                await page.bring_to_front()
            except Exception:
                pass

            d_url = direct_pdf_url(ref.get("doi", ""), ref.get("publisher", ""))
            if d_url:
                fast_attempt = await try_direct_pdf(
                    page,
                    ctx,
                    d_url,
                    pdf_dest,
                    stage="main_pdf",
                    allow_navigation=False,
                    close_other_pages=False,
                    cfg=self.run_ctx.config,
                    auto_mode=self.run_ctx.run_config.auto_mode,
                    event_bus=self.run_ctx.event_bus,
                    ref=ref,
                )
                if fast_attempt["state"] == STATUS_DOWNLOADED:
                    await close_page_quietly(page)
                    resumed = await redownload_fn(ctx, ref)
                    if resumed.get("pdf_status") == STATUS_ALREADY_EXISTS:
                        resumed["pdf_status"] = f"downloaded ({fast_attempt['size_kb']} KB)"
                    return resumed

            resume_state = await self._wait_for_resume_ready(page, ref.get("publisher", ""), "main_pdf", item.get("reason", ""))
            barrier = resume_state.get("barrier")
            if barrier:
                primary_reason = primary_reason or barrier["reason"]
                self.preserve_page(page, ref, "main_pdf", barrier["reason"])
                continue

            surface = resume_state.get("surface") or {}
            if surface.get("viewerish"):
                viewer_attempt = await fetch_pdf_from_viewer(
                    page,
                    ctx,
                    pdf_dest,
                    "main_pdf",
                    cfg=self.run_ctx.config,
                    event_bus=self.run_ctx.event_bus,
                    ref=ref,
                )
                if viewer_attempt["state"] == STATUS_DOWNLOADED:
                    if ref.get("publisher") == "elsevier":
                        self.mark_elsevier_hot("manual_resume_viewer_downloaded")
                    await close_page_quietly(page)
                    resumed = await redownload_fn(ctx, ref)
                    if resumed.get("pdf_status") == STATUS_ALREADY_EXISTS:
                        resumed["pdf_status"] = f"downloaded ({viewer_attempt['size_kb']} KB)"
                    return resumed
                if viewer_attempt["state"] == STATUS_MANUAL:
                    primary_reason = primary_reason or viewer_attempt["reason"]
                    self.preserve_page(page, ref, "main_pdf", viewer_attempt["reason"])
                    continue

            try:
                page_candidates = await collect_candidate_urls(page, ref.get("publisher", ""))
            except Exception:
                page_candidates = []
            nav_candidates = prioritized_browser_navigation_candidates(
                ref.get("publisher", ""),
                getattr(page, "url", ""),
                page_candidates,
                surface,
            )
            for nav_url in nav_candidates:
                nav_attempt = await try_browser_pdf_navigation_candidate(
                    ctx,
                    nav_url,
                    pdf_dest,
                    "main_pdf",
                    cfg=self.run_ctx.config,
                    auto_mode=self.run_ctx.run_config.auto_mode,
                    event_bus=self.run_ctx.event_bus,
                    ref=ref,
                )
                if nav_attempt["state"] == STATUS_DOWNLOADED:
                    if ref.get("publisher") == "elsevier":
                        self.mark_elsevier_hot("manual_resume_browser_nav_downloaded")
                    await close_page_quietly(page)
                    resumed = await redownload_fn(ctx, ref)
                    if resumed.get("pdf_status") == STATUS_ALREADY_EXISTS:
                        resumed["pdf_status"] = f"downloaded ({nav_attempt['size_kb']} KB)"
                    return resumed
                if nav_attempt["state"] == STATUS_MANUAL:
                    primary_reason = primary_reason or nav_attempt["reason"]

        if primary_reason:
            return {
                "id": ref["id"],
                "label": ref.get("label", ""),
                "doi": ref.get("doi", ""),
                "publisher": ref.get("publisher", ""),
                "pdf_status": f"manual_pending ({primary_reason})",
                "si_status": "skipped (manual_pending)",
                "pdf_history": append_history_text("", f"manual_pending ({primary_reason})"),
                "si_history": append_history_text("", "skipped (manual_pending)"),
                "retry_count": 0,
            }
        return None

    async def flush(
        self,
        ctx: Any,
        refs: list[dict[str, Any]],
        report: list[dict[str, Any]],
        pdf_dest_fn: Callable[[dict[str, Any]], Any],
        redownload_fn: Callable[[Any, dict[str, Any]], Awaitable[dict[str, Any]]],
        merge_row_fn: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
        upsert_row_fn: Callable[[list[dict[str, Any]], dict[str, Any]], None],
        *,
        force: bool = False,
        trigger: str = "",
    ) -> None:
        self.clean_pages()
        if not self.run_ctx.manual_pages:
            return
        if not force and self.manual_deferred:
            return
        auto_retried_elsevier_ids: set[int] = set()

        while True:
            if self.run_ctx.stop_requested:
                return
            self.clean_pages()
            if not self.run_ctx.manual_pages:
                self.manual_deferred = False
                return

            limit = self.queue_limit()
            if not force and len(self.run_ctx.manual_pages) < limit:
                return

            pending_ids = {int(item["id"]) for item in self.run_ctx.manual_pages if item.get("id") is not None}
            pending_refs = [r for r in refs if int(r["id"]) in pending_ids]
            hot_elsevier = any((item.get("publisher") or "") == "elsevier" for item in self.run_ctx.manual_pages)
            auto_retry_elsevier = (
                not force
                and hot_elsevier
                and self.should_auto_retry_elsevier_queue(self.run_ctx.manual_pages, auto_retried_elsevier_ids)
            )

            if auto_retry_elsevier:
                auto_retried_elsevier_ids.update(pending_ids)
                ans = "retry"
            else:
                ans = await self.channel.prompt_manual_queue(
                    list(self.run_ctx.manual_pages),
                    hot_elsevier=hot_elsevier,
                    force=force,
                    trigger=trigger,
                )

            if self.run_ctx.stop_requested or ans.strip().lower() in ("skip", "stop", "abort"):
                if not force:
                    self.manual_deferred = True
                return

            self.manual_deferred = False
            if hot_elsevier:
                self.mark_elsevier_hot("manual_queue_retry")

            queued_items = list(self.run_ctx.manual_pages)
            self.run_ctx.manual_retry_pages = [
                item for item in queued_items if item.get("page") and not item["page"].is_closed()
            ]
            self.run_ctx.manual_pages.clear()

            try:
                for ref in pending_refs:
                    if self.run_ctx.stop_requested:
                        break
                    ref_manual_items = [item for item in queued_items if int(item.get("id") or 0) == int(ref["id"])]
                    res = await self.resume_ref_from_manual_pages(
                        ctx,
                        ref,
                        pdf_dest_fn(ref),
                        ref_manual_items,
                        redownload_fn,
                    )
                    if res is None:
                        res = await redownload_fn(ctx, ref)
                    merged = res
                    for old in report:
                        if int(old["id"]) == int(ref["id"]):
                            merged = merge_row_fn(old, res)
                            break
                    upsert_row_fn(report, merged)
            finally:
                self.run_ctx.manual_retry_pages.clear()

            self.clean_pages()
            if not self.run_ctx.manual_pages or (not force and self.manual_deferred):
                return


__all__ = [
    "AutoInteractionChannel",
    "CLIInteractionChannel",
    "ELSEVIER_HOT_AUTO_RETRY_REASONS",
    "ELSEVIER_HOT_WINDOW_SECONDS",
    "GUIInteractionChannel",
    "InteractionChannel",
    "MANUAL_QUEUE_LIMIT_BY_PUBLISHER",
    "MANUAL_QUEUE_LIMIT_DEFAULT",
    "ManualQueueManager",
    "bring_page_to_front",
    "manual_item_resume_priority",
]
