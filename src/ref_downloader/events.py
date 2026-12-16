"""Non-blocking structured EventBus for JSONL logging, callbacks, and SSE fan-out."""

from __future__ import annotations

import asyncio
import json
import queue
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from ref_downloader.models import current_ref

EventCallback = Callable[[dict[str, Any]], None]


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _extract_ref_meta(ref: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    target = ref if ref is not None else (current_ref.get() or {})
    if not isinstance(target, dict):
        return {"ref_id": None, "label": None, "doi": None, "publisher": None}
    return {
        "ref_id": target.get("id"),
        "label": target.get("label"),
        "doi": target.get("doi"),
        "publisher": target.get("publisher"),
    }


class EventBus:
    """Thread-safe, non-blocking event bus writing JSONL logs and fanning out to SSE queues."""

    def __init__(
        self,
        events_path: Optional[Path] = None,
        fallback_path: Optional[Path] = None,
    ) -> None:
        self.events_path: Optional[Path] = Path(events_path) if events_path else None
        if fallback_path is not None:
            self.fallback_path: Optional[Path] = Path(fallback_path)
        elif self.events_path is not None:
            self.fallback_path = self.events_path.with_name("events-fallback.jsonl")
        else:
            self.fallback_path = None

        self._write_queue: queue.SimpleQueue[tuple[str, Any]] = queue.SimpleQueue()
        self._listeners: list[EventCallback] = []
        self._subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = []
        self._lock = threading.Lock()
        self._closed = False
        self._writer_thread: Optional[threading.Thread] = None

        if self.events_path is not None:
            self.events_path.parent.mkdir(parents=True, exist_ok=True)
            self._writer_thread = threading.Thread(
                target=self._writer_loop,
                name="refdl-eventbus-writer",
                daemon=True,
            )
            self._writer_thread.start()

    def _write_line(self, serialized: str) -> None:
        if self.events_path is None:
            return
        try:
            with open(self.events_path, "a", encoding="utf-8") as f:
                f.write(serialized)
            return
        except Exception as primary_err:
            if self.fallback_path is not None:
                try:
                    payload = json.loads(serialized)
                    payload["_log_fallback"] = True
                    payload["_log_error"] = str(primary_err)[:160]
                    with open(self.fallback_path, "a", encoding="utf-8") as f:
                        f.write(json.dumps(payload, ensure_ascii=False) + "\n")
                except Exception:
                    pass

    def _writer_loop(self) -> None:
        while True:
            kind, item = self._write_queue.get()
            if kind == "line":
                self._write_line(item)
            elif kind == "flush":
                item.set()
            elif kind == "stop":
                if item is not None:
                    item.set()
                break

    def add_listener(self, callback: EventCallback) -> None:
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def remove_listener(self, callback: EventCallback) -> None:
        with self._lock:
            self._listeners = [cb for cb in self._listeners if cb is not callback]

    def subscribe(
        self,
        loop: Optional[asyncio.AbstractEventLoop] = None,
        *,
        maxsize: int = 1000,
    ) -> asyncio.Queue[dict[str, Any]]:
        """Register an asyncio.Queue to receive emitted events (for SSE streaming)."""
        target_loop = loop or asyncio.get_running_loop()
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=maxsize)
        with self._lock:
            self._subscribers.append((target_loop, q))
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subscribers = [(lp, sub_q) for lp, sub_q in self._subscribers if sub_q is not q]

    @staticmethod
    def _deliver_to_async_queue(q: asyncio.Queue[dict[str, Any]], event: dict[str, Any]) -> None:
        if q.full():
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            pass

    def emit(
        self,
        stage: str,
        action: str,
        result: str,
        url: str = "",
        detail: str = "",
        ref: Optional[dict[str, Any]] = None,
        extra: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Emit an event without blocking the caller or asyncio event loop."""
        payload: dict[str, Any] = {
            "timestamp": now_iso(),
            "stage": stage,
            "action": action,
            "result": result,
            "url": url,
            "detail": detail,
        }
        payload.update(_extract_ref_meta(ref))
        if extra:
            payload.update(extra)

        if self._writer_thread is not None and not self._closed:
            serialized = json.dumps(payload, ensure_ascii=False) + "\n"
            self._write_queue.put(("line", serialized))

        with self._lock:
            listeners = list(self._listeners)
            subscribers = list(self._subscribers)

        for cb in listeners:
            try:
                cb(dict(payload))
            except Exception:
                pass

        for target_loop, q in subscribers:
            if target_loop.is_closed():
                continue
            try:
                target_loop.call_soon_threadsafe(
                    self._deliver_to_async_queue,
                    q,
                    dict(payload),
                )
            except RuntimeError:
                pass

        return payload

    def flush(self, timeout: float = 2.0) -> bool:
        """Wait until all queued JSONL lines up to this point are written to disk."""
        if self._writer_thread is None or self._closed:
            return True
        done = threading.Event()
        self._write_queue.put(("flush", done))
        return done.wait(timeout=timeout)

    def close(self, timeout: float = 2.0) -> None:
        """Flush queued events, wake SSE subscribers, and stop the background writer thread."""
        if self._closed:
            return
        self._closed = True
        with self._lock:
            subscribers = list(self._subscribers)
        for target_loop, q in subscribers:
            if target_loop.is_closed():
                continue
            try:
                target_loop.call_soon_threadsafe(
                    self._deliver_to_async_queue,
                    q,
                    {"_closed": True, "action": "server_closing"},
                )
            except RuntimeError:
                pass
        if self._writer_thread is not None:
            done = threading.Event()
            self._write_queue.put(("stop", done))
            done.wait(timeout=timeout)
            self._writer_thread.join(timeout=timeout)


def load_events_by_ref(events_path: Optional[Path]) -> dict[int, list[dict[str, Any]]]:
    """Read a JSONL events file and group events by integer ``ref_id``."""
    grouped: dict[int, list[dict[str, Any]]] = {}
    if not events_path or not Path(events_path).exists():
        return grouped

    with open(events_path, "r", encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                event = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            ref_id = event.get("ref_id")
            if ref_id is None:
                continue
            try:
                grouped.setdefault(int(ref_id), []).append(event)
            except (TypeError, ValueError):
                continue
    return grouped


__all__ = [
    "EventBus",
    "EventCallback",
    "load_events_by_ref",
    "now_iso",
]
