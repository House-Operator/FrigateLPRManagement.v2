"""TaskSupervisor — bounded, sharded worker pool with per-identity ordering.

Replaces v1's unbounded fire-and-forget handler tasks (C5). Work for the same
identity (e.g. a camera) always lands on the same worker queue, so it is
processed FIFO; different identities run in parallel. Every task's exception is
retrieved and metered — a failing handler never crashes its worker, and a
single graceful drain runs on shutdown.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from app.core.observability import get_logger, queue_depth

_log = get_logger("supervisor")

Job = Callable[[], Awaitable[None]]


class TaskSupervisor:
    def __init__(self, *, workers: int = 4, queue_max: int = 256) -> None:
        self._n = max(1, workers)
        self._queues: list[asyncio.Queue[Job | None]] = [
            asyncio.Queue(maxsize=queue_max) for _ in range(self._n)
        ]
        self._workers: list[asyncio.Task[None]] = []
        self._started = False

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        for i in range(self._n):
            self._workers.append(
                asyncio.create_task(self._worker(i), name=f"supervisor-worker-{i}")
            )

    async def submit(self, identity: str, job: Job) -> None:
        """Enqueue a job; applies backpressure when the shard queue is full."""
        shard = hash(identity) % self._n
        await self._queues[shard].put(job)
        self._update_depth()

    async def _worker(self, index: int) -> None:
        queue = self._queues[index]
        while True:
            job = await queue.get()
            try:
                if job is None:  # drain sentinel
                    return
                await job()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # retrieve + meter every exception
                _log.error("supervised_job_failed", worker=index, exc_info=exc)
            finally:
                queue.task_done()
                self._update_depth()

    async def drain(self, timeout_s: float = 10.0) -> None:
        """Graceful shutdown: let in-flight work finish, then stop workers."""
        if not self._started:
            return
        for queue in self._queues:
            await queue.put(None)
        try:
            async with asyncio.timeout(timeout_s):
                await asyncio.gather(*self._workers)
        except TimeoutError:
            _log.warning("supervisor_drain_timeout")
            for worker in self._workers:
                worker.cancel()
        self._started = False
        self._workers.clear()

    def _update_depth(self) -> None:
        queue_depth.set(sum(q.qsize() for q in self._queues))
