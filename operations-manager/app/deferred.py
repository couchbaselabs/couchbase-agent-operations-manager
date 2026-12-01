"""Writes that a caller does not need to wait for.

A gateway call produces a handful of records about itself - trace spans and
the run summary they fold into, an audit entry, cache-hit counters. Each is
a Couchbase round trip, and awaited one after another before the response
is returned they add up to more than the gateway's own decision took: a
tool call was paying for some fifteen sequential operations, most of them
bookkeeping about the call rather than part of it.

`submit()` hands such a write to a background writer and returns at once.
Three properties matter more than the mechanism:

  - Order is kept where it means something. Writes submitted under the same
    key always go through the same writer, one at a time, in submission
    order. A run's spans are keyed by trace ID, so its summary - a
    read-modify-write - is folded serially instead of racing itself; the
    lifetime-stats document is keyed by its own name, so its CAS loop stops
    contending with other requests in this process.
  - Nothing is dropped and nothing grows without bound. A writer whose
    queue is full makes `submit()` run the write inline, which is the old
    behaviour: under sustained overload the caller waits again, rather than
    the process accumulating work it cannot finish. (A write run inline this way is
    not ordered against the ones still queued under its key.)
  - Nothing is lost on a clean stop. `drain()` runs at shutdown and waits
    for what is queued.

What is not kept is durability-before-response: a process killed outright
loses the writes still queued. Everything routed through here was already
best-effort (a failed write is logged, never raised to the caller) except
in that one respect, and DEFERRED_WRITES_ENABLED=false restores it.
"""
import asyncio
import logging
import zlib
from collections.abc import Awaitable, Callable

from config import DEFERRED_WRITE_QUEUE_SIZE, DEFERRED_WRITE_WORKERS, DEFERRED_WRITES_ENABLED

logger = logging.getLogger("operations-manager.deferred")

_queues: list[asyncio.Queue] = []
_workers: list[asyncio.Task] = []
stats = {"deferred": 0, "inline": 0, "failed": 0}


def running() -> bool:
    return bool(_workers)


def start() -> None:
    """Start the writers on the running loop. Until this is called (and
    after `drain()`), `submit()` writes inline."""
    if _workers or not DEFERRED_WRITES_ENABLED:
        return
    for i in range(DEFERRED_WRITE_WORKERS):
        queue: asyncio.Queue = asyncio.Queue(maxsize=DEFERRED_WRITE_QUEUE_SIZE)
        _queues.append(queue)
        _workers.append(asyncio.create_task(_work(queue), name=f"deferred-writes-{i}"))
    logger.info("Deferred writes on: %d writer(s)", DEFERRED_WRITE_WORKERS)


async def _run(label: str, write: Callable[[], Awaitable]) -> None:
    try:
        await write()
    except Exception as exc:  # noqa: BLE001
        stats["failed"] += 1
        logger.warning("Deferred write failed (%s): %s", label, exc)


async def _work(queue: asyncio.Queue) -> None:
    while True:
        item = await queue.get()
        try:
            if item is None:
                return
            await _run(*item)
        finally:
            queue.task_done()


async def submit(key: str, write: Callable[[], Awaitable], label: str = "write") -> None:
    """Run `write()` in the background, in order with every other write
    submitted under `key`. Never raises: a failed write is logged."""
    if not _workers:
        stats["inline"] += 1
        await _run(label, write)
        return
    queue = _queues[zlib.crc32(key.encode("utf-8", "replace")) % len(_queues)]
    try:
        queue.put_nowait((label, write))
        stats["deferred"] += 1
    except asyncio.QueueFull:
        stats["inline"] += 1
        await _run(label, write)


def pending() -> int:
    return sum(q.qsize() for q in _queues)


async def drain(timeout: float = 15.0) -> int:
    """Stop accepting background work and wait for what is queued. Returns
    how many writes were still queued when the timeout ran out (0 on a
    clean drain)."""
    if not _workers:
        return 0
    workers, queues = list(_workers), list(_queues)
    _workers.clear()  # submit() writes inline from here on
    for queue in queues:
        await queue.put(None)
    done, not_done = await asyncio.wait(workers, timeout=timeout)
    left = sum(q.qsize() for q in queues) if not_done else 0
    for task in not_done:
        task.cancel()
    _queues.clear()
    if left:
        logger.warning("Shutdown: %d deferred write(s) were not flushed within %.0fs", left, timeout)
    return left
