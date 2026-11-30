"""Regression tests: abandoned streamable-HTTP sessions must not accumulate.

Clients such as claude.ai open new MCP sessions and never send DELETE. Without
an idle timeout the SDK session manager keeps every one of them (server task,
streams, request state) for the life of the process, which drove the hosted
chat MCP to its 512 MiB limit.
"""

import asyncio

import httpx
import pytest
from fastmcp import FastMCP

import fastmcp.server.http as fastmcp_http
from core import session_idle
from core.session_idle import (
    DEFAULT_SESSION_IDLE_TIMEOUT_SECONDS,
    IdleTimeoutStreamableHTTPSessionManager,
    SESSION_IDLE_TIMEOUT_ENV,
    get_session_idle_timeout,
    install_session_idle_timeout,
)

_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


def _session_manager(app):
    for route in app.routes:
        endpoint = getattr(route, "endpoint", None)
        endpoint = getattr(endpoint, "app", endpoint)
        if getattr(endpoint, "session_manager", None) is not None:
            return endpoint.session_manager
    raise AssertionError("streamable-HTTP session manager not found")


async def _open_abandoned_session(client: httpx.AsyncClient) -> str:
    """initialize -> initialized -> tools/call, then walk away (no DELETE)."""
    resp = await client.post(
        "/mcp",
        headers=_HEADERS,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        },
    )
    assert resp.status_code == 200, resp.text
    session_id = resp.headers["mcp-session-id"]
    headers = dict(
        _HEADERS,
        **{"mcp-session-id": session_id, "mcp-protocol-version": "2025-06-18"},
    )
    await client.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    resp = await client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "echo", "arguments": {"text": "hi"}},
        },
    )
    assert resp.status_code == 200, resp.text
    return session_id


async def _live_sessions_after_abandoning(n: int, settle_seconds: float) -> int:
    mcp = FastMCP("idle-test")

    @mcp.tool
    def echo(text: str) -> str:
        return text

    app = mcp.http_app(path="/mcp")
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://localhost"
        ) as client:
            for _ in range(n):
                await _open_abandoned_session(client)
            manager = _session_manager(app)
            assert len(manager._server_instances) == n
            await asyncio.sleep(settle_seconds)
            return len(manager._server_instances)


@pytest.fixture
def installed(monkeypatch):
    original = fastmcp_http.StreamableHTTPSessionManager
    install_session_idle_timeout()
    yield
    monkeypatch.setattr(fastmcp_http, "StreamableHTTPSessionManager", original)


def test_core_server_installs_idle_timeout_manager():
    import core.server  # noqa: F401  (import installs the hook)

    assert (
        fastmcp_http.StreamableHTTPSessionManager
        is IdleTimeoutStreamableHTTPSessionManager
    )


def test_install_is_idempotent(installed):
    install_session_idle_timeout()
    assert (
        fastmcp_http.StreamableHTTPSessionManager
        is IdleTimeoutStreamableHTTPSessionManager
    )


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, DEFAULT_SESSION_IDLE_TIMEOUT_SECONDS),
        ("", DEFAULT_SESSION_IDLE_TIMEOUT_SECONDS),
        ("600", 600.0),
        ("0", None),
        ("off", None),
        ("-5", None),
        ("bogus", DEFAULT_SESSION_IDLE_TIMEOUT_SECONDS),
    ],
)
def test_get_session_idle_timeout(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv(SESSION_IDLE_TIMEOUT_ENV, raising=False)
    else:
        monkeypatch.setenv(SESSION_IDLE_TIMEOUT_ENV, raw)
    assert get_session_idle_timeout() == expected


def test_manager_defaults_timeout_but_respects_explicit_and_stateless(monkeypatch):
    monkeypatch.setenv(SESSION_IDLE_TIMEOUT_ENV, "42")
    app = object()
    assert IdleTimeoutStreamableHTTPSessionManager(app=app).session_idle_timeout == 42
    assert (
        IdleTimeoutStreamableHTTPSessionManager(
            app=app, session_idle_timeout=7
        ).session_idle_timeout
        == 7
    )
    # The SDK rejects an idle timeout in stateless mode; we must not add one.
    assert (
        IdleTimeoutStreamableHTTPSessionManager(
            app=app, stateless=True
        ).session_idle_timeout
        is None
    )


@pytest.mark.asyncio
async def test_without_timeout_abandoned_sessions_accumulate(monkeypatch, installed):
    """Documents the leak: with reaping disabled nothing is ever released."""
    monkeypatch.setenv(SESSION_IDLE_TIMEOUT_ENV, "off")
    assert await _live_sessions_after_abandoning(5, settle_seconds=0.6) == 5


@pytest.mark.asyncio
async def test_abandoned_sessions_are_reaped_after_idle_timeout(monkeypatch, installed):
    monkeypatch.setenv(SESSION_IDLE_TIMEOUT_ENV, "0.3")
    assert await _live_sessions_after_abandoning(5, settle_seconds=1.0) == 0


def test_install_refuses_unknown_manager(monkeypatch, caplog):
    sentinel = type("SomethingElse", (), {})
    monkeypatch.setattr(fastmcp_http, "StreamableHTTPSessionManager", sentinel)
    install_session_idle_timeout()
    assert fastmcp_http.StreamableHTTPSessionManager is sentinel
    assert "NOT installed" in caplog.text
    assert session_idle.logger.name == "core.session_idle"
