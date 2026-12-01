"""Thin helpers for talking to downstream MCP servers over Streamable HTTP -
the same client machinery a real MCP-aware agent would use, just wrapped so
the operations manager can call it on the caller's behalf after authorization.

Two things ride along with every request beyond the MCP payload itself:

  - The headers built by app/server_auth.py: the registered server's own
    credential, plus a signed assertion of which role and subject this call
    is actually for. Without the latter a downstream server sees only "the
    gateway" and can neither apply its own per-principal policy nor log the
    real caller.
  - A timeout. A downstream that never answers would otherwise hold a
    request here open indefinitely, which is how one unhealthy MCP server
    becomes an outage of the whole gateway. The bound comes from the
    governance policy (see app/governance.py) so it is one operator-visible
    setting rather than a constant buried here.

`read_timeout_seconds` on the session covers the MCP request itself, while
the transport `timeout` covers establishing and writing to the connection;
both are set from the same value so a hung downstream fails at a
predictable moment rather than at whichever bound happens to be lower.
"""
import asyncio
import json
import logging
import time
from datetime import timedelta

import httpx
from mcp import ClientSession, McpError
from mcp.client.streamable_http import streamablehttp_client

from config import MCP_SESSION_IDLE_SECONDS, MCP_SESSION_POOL_SIZE

logger = logging.getLogger("operations-manager.mcp_client")

DEFAULT_TIMEOUT_SECONDS = 30


def exception_text(exc: BaseException) -> str:
    """Flatten an ExceptionGroup to its innermost message(s).

    The MCP Python client runs its transport under anyio task groups, so
    any failure past the TCP connect - a refused connection, a 401 from the
    downstream, a JSON-RPC error, a read timeout - surfaces as
    `ExceptionGroup("unhandled errors in a TaskGroup (1 sub-exception)")`.
    That string is what callers would otherwise see in a 502 and in the
    audit log, and it says nothing about what actually went wrong. Walk the
    group and report the leaves instead.
    """
    seen: list[str] = []
    stack: list[BaseException] = [exc]
    while stack:
        e = stack.pop()
        subs = getattr(e, "exceptions", None)
        if subs:
            stack.extend(subs)
        else:
            seen.append(f"{e.__class__.__name__}: {e}" if str(e) else e.__class__.__name__)
    return "; ".join(dict.fromkeys(seen)) or exc.__class__.__name__


async def list_tools(mcp_url: str, headers: dict | None = None, timeout_seconds: int | None = None) -> list[dict]:
    """Return [{name, description, input_schema}, ...] for one MCP server."""
    timeout = timeout_seconds or DEFAULT_TIMEOUT_SECONDS
    async with streamablehttp_client(mcp_url, headers=headers or None, timeout=timeout) as (read, write, _):
        async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=timeout)) as session:
            await session.initialize()
            result = await session.list_tools()
            return [
                {
                    "name": t.name,
                    "description": t.description or "",
                    "input_schema": t.inputSchema or {},
                }
                for t in result.tools
            ]


def _unpack_result(result) -> dict:
    """A tool's structured result, falling back to the first text content
    block if it has no structured output."""
    if result.isError:
        text = result.content[0].text if result.content else "tool call failed"
        raise RuntimeError(text)
    if result.structuredContent is not None:
        return result.structuredContent
    if result.content:
        text = getattr(result.content[0], "text", str(result.content[0]))
        try:
            return json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return {"text": text}
    return {}


async def _call_tool_once(
    mcp_url: str, tool_name: str, arguments: dict, headers: dict | None, timeout: int,
) -> dict:
    """One call on a session opened for it and closed after it: connect,
    initialize, call, terminate. The path every call took before sessions
    were pooled, and still the path when the pool is off or full."""
    async with streamablehttp_client(mcp_url, headers=headers or None, timeout=timeout) as (read, write, _):
        async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=timeout)) as session:
            await session.initialize()
            return _unpack_result(await session.call_tool(tool_name, arguments))


# ---------------------------------------------------------------------------
# Session pool
# ---------------------------------------------------------------------------
# Opening a session per tool call costs a TCP (and usually TLS) handshake,
# an `initialize` round trip, the `initialized` notification and a DELETE to
# terminate - four requests to the downstream server around the one that
# does the work. An agent that fans a question out into twenty searches pays
# that twenty times. The pool keeps initialized sessions open per downstream
# server and reuses them.
#
# Two properties of the MCP client shape the design:
#
#   - Its transport and session are anyio task groups, which must be entered
#     and exited by the same task. So each pooled session is owned by one
#     long-lived task that opens it, serves calls handed to it over a queue,
#     and closes it - request handlers never touch the context managers.
#   - Headers are fixed when a transport is created, but this gateway signs
#     a fresh caller-identity assertion (role, subject, trace, tool,
#     timestamp) for every call. So a pooled transport is created with no
#     headers of its own and an httpx auth hook that stamps the *current
#     call's* headers onto each outgoing request. A session serves exactly
#     one call at a time, which is what makes "current" unambiguous: the
#     downstream never sees one caller's assertion on another caller's call.
#
# A call that finds every session for its server busy and the pool at its
# ceiling runs on a one-shot session instead of waiting, so pooling is never
# slower than not pooling.


class _CallHeaders(httpx.Auth):
    """Stamps the headers of the call a session is currently serving onto
    every request its transport sends."""

    def __init__(self) -> None:
        self.headers: dict = {}

    def auth_flow(self, request):
        for name, value in self.headers.items():
            request.headers[name] = value
        yield request


class _PooledSession:
    def __init__(self, pool: "_SessionPool", key: tuple, mcp_url: str, timeout: int) -> None:
        self.pool = pool
        self.key = key
        self.mcp_url = mcp_url
        self.timeout = timeout
        self.auth = _CallHeaders()
        self.dead = False
        self.calls = 0
        self.last_used = time.monotonic()
        self._jobs: asyncio.Queue = asyncio.Queue()
        self._ready: asyncio.Future = asyncio.get_running_loop().create_future()
        self._current: asyncio.Future | None = None
        self._task: asyncio.Task | None = None

    async def start(self, headers: dict | None) -> None:
        """Open and initialize the session. The initialize request carries
        the headers of the call that caused the session to be opened."""
        self.auth.headers = dict(headers or {})
        self._task = asyncio.create_task(self._run(), name=f"mcp-session {self.mcp_url}")
        await self._ready

    async def call(self, tool_name: str, arguments: dict, headers: dict | None, timeout: int):
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._jobs.put_nowait((future, tool_name, arguments, dict(headers or {}), timeout))
        return await future

    def close(self) -> None:
        self.dead = True
        self._jobs.put_nowait(None)

    async def wait_closed(self, timeout: float = 5.0) -> None:
        if self._task is None or self._task.done():
            return
        try:
            await asyncio.wait_for(asyncio.shield(self._task), timeout)
        except Exception:  # noqa: BLE001
            self._task.cancel()

    @staticmethod
    def _settle(future: asyncio.Future | None, exc: BaseException | None = None, result=None) -> None:
        # The caller may have gone away (client disconnect cancels the
        # future it was awaiting); the call still ran to completion here.
        if future is None or future.done():
            return
        if exc is None:
            future.set_result(result)
        elif isinstance(exc, asyncio.CancelledError):
            future.set_exception(RuntimeError("MCP session closed during the call"))
        else:
            future.set_exception(exc)

    async def _run(self) -> None:
        try:
            async with streamablehttp_client(self.mcp_url, timeout=self.timeout, auth=self.auth) as (read, write, _):
                async with ClientSession(
                    read, write, read_timeout_seconds=timedelta(seconds=self.timeout)
                ) as session:
                    await session.initialize()
                    if not self._ready.done():
                        self._ready.set_result(None)
                    while True:
                        job = await self._jobs.get()
                        if job is None:
                            return
                        self._current, tool_name, arguments, headers, timeout = job
                        self.auth.headers = headers
                        try:
                            result = await session.call_tool(
                                tool_name, arguments, read_timeout_seconds=timedelta(seconds=timeout)
                            )
                        except McpError as exc:
                            # A JSON-RPC error reply. The session itself is
                            # fine unless the server says it no longer knows
                            # it (restarted, or expired it on its side).
                            if _session_terminated(exc):
                                self.dead = True
                            self._settle(self._current, exc)
                            self._current = None
                            if self.dead:
                                return
                        else:
                            self._settle(self._current, result=result)
                            self._current = None
                        self.calls += 1
                        self.pool.release(self)
        except BaseException as exc:  # noqa: BLE001
            # A transport failure surfaces here, not at the call: the MCP
            # client sends each request from its own task group, so a
            # refused connection or a 401 tears the group down and arrives
            # as an ExceptionGroup when the context managers unwind.
            self.dead = True
            if not self._ready.done():
                self._settle(self._ready, exc)
            self._settle(self._current, exc)
            self._current = None
            if isinstance(exc, asyncio.CancelledError):
                raise
        finally:
            self.dead = True
            self.pool.discard(self)
            if not self._ready.done():
                self._ready.set_exception(RuntimeError("MCP session closed before it was ready"))
            while not self._jobs.empty():
                job = self._jobs.get_nowait()
                if job is not None:
                    self._settle(job[0], RuntimeError("MCP session closed before the call was sent"))


def _session_terminated(exc: BaseException) -> bool:
    return isinstance(exc, McpError) and "session terminated" in str(exc).lower()


def _not_delivered(exc: BaseException) -> bool:
    """True only when a failed call provably never reached the tool: the
    downstream refused the connection, or answered that it does not know
    the session. Anything else - a read timeout, a dropped connection
    mid-request - may have run the tool, so it is never retried."""
    stack: list[BaseException] = [exc]
    leaves: list[BaseException] = []
    while stack:
        e = stack.pop()
        subs = getattr(e, "exceptions", None)
        if subs:
            stack.extend(subs)
        else:
            leaves.append(e)
    return bool(leaves) and all(
        isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)) or _session_terminated(e) for e in leaves
    )


class _SessionPool:
    def __init__(self) -> None:
        self._idle: dict[tuple, list[_PooledSession]] = {}
        self._count: dict[tuple, int] = {}
        self._all: set[_PooledSession] = set()
        self.stats = {"opened": 0, "reused": 0, "overflow": 0, "retried": 0}

    def _take_idle(self, key: tuple) -> _PooledSession | None:
        idle = self._idle.get(key) or []
        now = time.monotonic()
        while idle:
            session = idle.pop()  # most recently used first
            if session.dead:
                continue
            if now - session.last_used > MCP_SESSION_IDLE_SECONDS:
                session.close()
                continue
            return session
        return None

    def release(self, session: _PooledSession) -> None:
        session.last_used = time.monotonic()
        if session.dead:
            return
        self._idle.setdefault(session.key, []).append(session)

    def discard(self, session: _PooledSession) -> None:
        if session in self._all:
            self._all.discard(session)
            self._count[session.key] = max(0, self._count.get(session.key, 1) - 1)
        idle = self._idle.get(session.key)
        if idle and session in idle:
            idle.remove(session)

    async def _open(self, key: tuple, mcp_url: str, headers: dict | None, timeout: int) -> _PooledSession | None:
        if self._count.get(key, 0) >= MCP_SESSION_POOL_SIZE:
            return None
        session = _PooledSession(self, key, mcp_url, timeout)
        self._count[key] = self._count.get(key, 0) + 1
        self._all.add(session)
        self.stats["opened"] += 1
        await session.start(headers)
        return session

    async def call(self, mcp_url: str, tool_name: str, arguments: dict, headers: dict | None, timeout: int) -> dict:
        key = (mcp_url, timeout)
        session = self._take_idle(key)
        if session is not None:
            self.stats["reused"] += 1
            try:
                return _unpack_result(await session.call(tool_name, arguments, headers, timeout))
            except Exception as exc:  # noqa: BLE001
                if not _not_delivered(exc):
                    raise
                # The session went stale while idle (the downstream was
                # restarted or dropped it). The call never ran, so it is
                # safe to send once more on a fresh session.
                self.stats["retried"] += 1
                logger.info("Pooled MCP session for %s was stale (%s) - reopening", mcp_url, exception_text(exc))

        session = await self._open(key, mcp_url, headers, timeout)
        if session is None:
            self.stats["overflow"] += 1
            return await _call_tool_once(mcp_url, tool_name, arguments, headers, timeout)
        return _unpack_result(await session.call(tool_name, arguments, headers, timeout))

    def sweep(self) -> int:
        """Close sessions idle past MCP_SESSION_IDLE_SECONDS. Called
        periodically so a server that is no longer called does not keep
        connections open until the process exits."""
        now, closed = time.monotonic(), 0
        for key, idle in list(self._idle.items()):
            keep = []
            for session in idle:
                if session.dead:
                    continue
                if now - session.last_used > MCP_SESSION_IDLE_SECONDS:
                    session.close()
                    closed += 1
                else:
                    keep.append(session)
            self._idle[key] = keep
        return closed

    async def close_all(self) -> None:
        sessions = list(self._all)
        self._idle.clear()
        for session in sessions:
            session.close()
        for session in sessions:
            await session.wait_closed()


_pool = _SessionPool()


def pool_stats() -> dict:
    return {**_pool.stats, "open": len(_pool._all), "idle": sum(len(v) for v in _pool._idle.values())}


def sweep_idle_sessions() -> int:
    return _pool.sweep()


async def close_sessions() -> None:
    """Terminate every pooled session. Called once at shutdown."""
    await _pool.close_all()


async def call_tool(
    mcp_url: str,
    tool_name: str,
    arguments: dict,
    headers: dict | None = None,
    timeout_seconds: int | None = None,
) -> dict:
    """Invoke one tool on one MCP server and return its structured result
    (falling back to the first text content block if a tool has no
    structured output).

    Runs on a pooled session for that server when MCP_SESSION_POOL_SIZE > 0
    (see the session pool above), otherwise on a session opened for this one
    call."""
    timeout = int(timeout_seconds or DEFAULT_TIMEOUT_SECONDS)
    if MCP_SESSION_POOL_SIZE <= 0:
        return await _call_tool_once(mcp_url, tool_name, arguments, headers, timeout)
    return await _pool.call(mcp_url, tool_name, arguments, headers, timeout)
