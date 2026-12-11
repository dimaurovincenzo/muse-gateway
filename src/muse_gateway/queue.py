"""Turn queue: one turn per chat at a time, plus a global cap of concurrent turns on the LinkSession."""

from __future__ import annotations

import asyncio
import contextlib
import time

from . import metrics


class Busy(Exception):
    def __init__(self, retry_after: float):
        super().__init__("queue full")
        self.retry_after = retry_after


class TurnQueue:
    def __init__(self, max_concurrent: int, wait_s: float):
        self._slots = asyncio.Semaphore(max(1, max_concurrent))
        self._chat_locks: dict[str, asyncio.Lock] = {}
        self.wait_s = wait_s
        self.max_concurrent = max(1, max_concurrent)
        self.queued = 0
        self.inflight = 0

    @contextlib.asynccontextmanager
    async def slot(self, chat: str):
        lock = self._chat_locks.setdefault(chat, asyncio.Lock())
        t0 = time.monotonic()
        self.queued += 1
        metrics.QUEUED.set(self.queued)
        got_lock = got_slot = False
        try:
            try:
                await asyncio.wait_for(lock.acquire(), self.wait_s)
                got_lock = True
                left = max(0.01, self.wait_s - (time.monotonic() - t0))
                await asyncio.wait_for(self._slots.acquire(), left)
                got_slot = True
            except TimeoutError:
                raise Busy(retry_after=10.0) from None
            finally:
                self.queued -= 1
                metrics.QUEUED.set(self.queued)
            metrics.QUEUE_SECONDS.observe(time.monotonic() - t0)
            self.inflight += 1
            metrics.INFLIGHT.set(self.inflight)
            try:
                yield time.monotonic() - t0
            finally:
                self.inflight -= 1
                metrics.INFLIGHT.set(self.inflight)
        finally:
            if got_slot:
                self._slots.release()
            if got_lock:
                lock.release()
