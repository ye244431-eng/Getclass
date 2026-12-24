"""One budget for monitoring, verification and selection requests."""
from __future__ import annotations

import asyncio
from collections import deque
import heapq
import time


class RequestScheduler:
    def __init__(self, interval: float, budget: int) -> None:
        self.interval = interval
        self.budget = budget
        self.sent: deque[float] = deque()
        self.deferred_until = 0.0
        self.next_read_at = 0.0
        self._pending: list[tuple[int, int, bool, asyncio.Future]] = []
        self._sequence = 0
        self._wake = asyncio.Event()
        self._worker: asyncio.Task | None = None
        self.last_queue_delay_ms = 0.0
        self.total_sent = 0

    async def acquire(self, priority: int = 2, urgent: bool = False) -> None:
        future = asyncio.get_running_loop().create_future()
        self._sequence += 1
        heapq.heappush(self._pending, (priority, self._sequence, urgent, future))
        self._wake.set()
        started = time.monotonic()
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._dispatch())
        try:
            await future
            self.last_queue_delay_ms = (time.monotonic() - started) * 1000
        finally:
            if not future.done():
                future.cancel()
            self._wake.set()

    async def _dispatch(self) -> None:
        while self._pending:
            self._wake.clear()
            while self._pending and self._pending[0][3].cancelled():
                heapq.heappop(self._pending)
            if not self._pending:
                break
            now = time.monotonic()
            self._expire(now)
            priority, _, urgent, future = self._pending[0]
            allowed_at = max(now, self.deferred_until)
            if not urgent:
                allowed_at = max(allowed_at, self.next_read_at)
            if len(self.sent) >= self.budget:
                allowed_at = max(allowed_at, self.sent[0] + 60)
            if allowed_at > now:
                try:
                    await asyncio.wait_for(self._wake.wait(), allowed_at - now)
                except (TimeoutError, asyncio.TimeoutError):
                    pass
                continue
            heapq.heappop(self._pending)
            if future.done():
                continue
            self.sent.append(now)
            self.total_sent += 1
            self.next_read_at = max(self.next_read_at, now + self.interval)
            future.set_result(None)

    def _expire(self, now: float) -> None:
        while self.sent and self.sent[0] <= now - 60:
            self.sent.popleft()

    def defer(self, seconds: float) -> None:
        self.deferred_until = max(self.deferred_until, time.monotonic() + max(0, seconds))
        self._wake.set()

    def clear_defer(self) -> None:
        self.deferred_until = 0.0
        self._wake.set()

    def snapshot(self) -> dict:
        now = time.monotonic()
        self._expire(now)
        return {"requests_last_minute": len(self.sent),
                "total_requests": self.total_sent,
                "budget_remaining": max(0, self.budget - len(self.sent)),
                "cooldown_seconds": max(0, self.deferred_until - now),
                "queue_delay_ms": round(self.last_queue_delay_ms, 2)}

    async def close(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
        for _, _, _, future in self._pending:
            future.cancel()
        self._pending.clear()
