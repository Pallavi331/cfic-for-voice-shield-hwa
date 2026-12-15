"""Bounded concurrency and queue management for CFIC API Gateway inference requests."""

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from typing import AsyncGenerator
from app.core.config import settings
from app.core.errors import QueueTimeoutException, ServiceOverloadedException

logger = logging.getLogger("concurrency_manager")


class ConcurrencyManager:
    """Manages active inference concurrency and bounded queue capacity."""

    def __init__(
        self,
        max_concurrency: int = 10,
        max_queue: int = 20,
        queue_timeout: float = 10.0,
    ):
        self.max_concurrency = max_concurrency
        self.max_queue = max_queue
        self.queue_timeout = queue_timeout

        self._cond = asyncio.Condition()
        self._active_count = 0
        self._waiting_count = 0
        self._cleanup_tasks: set[asyncio.Task[None]] = set()

        # Diagnostics & Metrics
        self.total_processed = 0
        self.total_rejected = 0
        self.total_timeouts = 0

    @property
    def active_count(self) -> int:
        return self._active_count

    @property
    def waiting_count(self) -> int:
        return self._waiting_count

    def configure(
        self,
        max_concurrency: int | None = None,
        max_queue: int | None = None,
        queue_timeout: float | None = None,
    ) -> None:
        """Dynamically configure limits and reset state."""
        if max_concurrency is not None:
            self.max_concurrency = max_concurrency
        if max_queue is not None:
            self.max_queue = max_queue
        if queue_timeout is not None:
            self.queue_timeout = queue_timeout
        self.reset()

    def reset(self) -> None:
        """Reset concurrency manager state (useful in test teardowns)."""
        self._cond = asyncio.Condition()
        self._active_count = 0
        self._waiting_count = 0
        self._cleanup_tasks = set()
        self.total_processed = 0
        self.total_rejected = 0
        self.total_timeouts = 0

    async def _release_slot(self) -> None:
        """Release an acquired execution slot and wake one waiting task if needed."""
        async with self._cond:
            self._active_count -= 1
            self.total_processed += 1
            if self._waiting_count > 0:
                self._cond.notify(1)

    @asynccontextmanager
    async def acquire_slot(self) -> AsyncGenerator[float, None]:
        """Context manager acquiring an execution slot under bounded concurrency.

        Yields queue_wait_ms (time spent waiting in queue).
        Raises ServiceOverloadedException (503) if queue capacity is exceeded.
        Raises QueueTimeoutException (504) if waiting exceeds timeout.
        """
        queue_start = time.perf_counter()

        async with self._cond:
            if self._active_count < self.max_concurrency:
                self._active_count += 1
            else:
                if self._waiting_count >= self.max_queue:
                    self.total_rejected += 1
                    logger.warning(
                        f"Inference queue saturated: {self._waiting_count} waiting >= {self.max_queue} max_queue, "
                        f"{self._active_count}/{self.max_concurrency} active. Rejecting request."
                    )
                    raise ServiceOverloadedException(
                        retry_after=5,
                        detail=f"Inference queue at capacity ({self._waiting_count}/{self.max_queue}). Please retry shortly.",
                    )

                self._waiting_count += 1
                deadline = time.monotonic() + self.queue_timeout
                try:
                    while self._active_count >= self.max_concurrency:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise asyncio.TimeoutError
                        await asyncio.wait_for(self._cond.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    self._waiting_count -= 1
                    self.total_timeouts += 1
                    if self._active_count < self.max_concurrency and self._waiting_count > 0:
                        self._cond.notify(1)
                    logger.warning(f"Inference queue timeout after {self.queue_timeout}s.")
                    raise QueueTimeoutException(
                        f"Request timed out after {self.queue_timeout}s waiting for an inference execution slot."
                    )
                except BaseException:
                    self._waiting_count -= 1
                    if self._active_count < self.max_concurrency and self._waiting_count > 0:
                        self._cond.notify(1)
                    raise

                self._waiting_count -= 1
                self._active_count += 1

        queue_wait_ms = round((time.perf_counter() - queue_start) * 1000, 2)

        try:
            yield queue_wait_ms
        finally:
            release_task = asyncio.create_task(self._release_slot())
            self._cleanup_tasks.add(release_task)
            release_task.add_done_callback(self._cleanup_tasks.discard)
            try:
                await asyncio.shield(release_task)
            except asyncio.CancelledError:
                # Re-raise cancellation to the caller while release_task finishes in background.
                raise


# Default global concurrency manager configured from application settings
concurrency_manager = ConcurrencyManager(
    max_concurrency=settings.max_concurrent_inferences,
    max_queue=settings.max_queue_capacity,
    queue_timeout=settings.queue_timeout_seconds,
)
