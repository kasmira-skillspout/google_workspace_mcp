"""
Idle-timeout reaping for stateful streamable-HTTP MCP sessions.

The MCP SDK's ``StreamableHTTPSessionManager`` keeps every stateful session in
``_server_instances`` until the client sends ``DELETE /mcp`` or the session
crashes. FastMCP 3.x constructs the manager without ``session_idle_timeout``, so
on a long-running server every session a client abandons (claude.ai opens a new
pair of sessions per conversation and never sends DELETE) stays resident with
its server task, memory streams and request state for the life of the process.
That is unbounded growth: on the hosted chat-only deployment it accumulated
hundreds of sessions between restarts.

``install_session_idle_timeout()`` swaps the manager class FastMCP uses for a
subclass that defaults ``session_idle_timeout`` so idle sessions are reaped. A
client that later reuses a reaped session id gets HTTP 404, which the MCP spec
requires clients to handle by starting a new session.

Configuration:
    WORKSPACE_MCP_SESSION_IDLE_TIMEOUT  seconds of inactivity before a session is
                                        reaped (default 1800). ``0``, ``off``,
                                        ``none`` or ``false`` disables reaping.
"""

import logging
import os
from typing import Optional

from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

logger = logging.getLogger(__name__)

SESSION_IDLE_TIMEOUT_ENV = "WORKSPACE_MCP_SESSION_IDLE_TIMEOUT"
DEFAULT_SESSION_IDLE_TIMEOUT_SECONDS = 1800.0

_DISABLED_VALUES = frozenset({"0", "off", "none", "false", "disabled"})


def get_session_idle_timeout() -> Optional[float]:
    """Return the configured idle timeout in seconds, or None when disabled."""
    raw = os.getenv(SESSION_IDLE_TIMEOUT_ENV)
    if raw is None or raw.strip() == "":
        return DEFAULT_SESSION_IDLE_TIMEOUT_SECONDS
    value = raw.strip().lower()
    if value in _DISABLED_VALUES:
        return None
    try:
        seconds = float(value)
    except ValueError:
        logger.warning(
            "Invalid %s=%r; using default %ss",
            SESSION_IDLE_TIMEOUT_ENV,
            raw,
            DEFAULT_SESSION_IDLE_TIMEOUT_SECONDS,
        )
        return DEFAULT_SESSION_IDLE_TIMEOUT_SECONDS
    if seconds <= 0:
        return None
    return seconds


class IdleTimeoutStreamableHTTPSessionManager(StreamableHTTPSessionManager):
    """Session manager that reaps idle stateful sessions by default."""

    def __init__(self, *args, **kwargs):
        if not kwargs.get("stateless") and kwargs.get("session_idle_timeout") is None:
            timeout = get_session_idle_timeout()
            if timeout is not None:
                kwargs["session_idle_timeout"] = timeout
        super().__init__(*args, **kwargs)
        if self.session_idle_timeout is not None:
            logger.info(
                "Streamable-HTTP session idle timeout: %ss", self.session_idle_timeout
            )


def install_session_idle_timeout() -> None:
    """Make FastMCP's http_app() build sessions with an idle timeout.

    FastMCP looks the class up from ``fastmcp.server.http`` each time the app
    lifespan starts, so replacing the module attribute is enough. Idempotent.
    """
    import fastmcp.server.http as fastmcp_http

    current = getattr(fastmcp_http, "StreamableHTTPSessionManager", None)
    if current is IdleTimeoutStreamableHTTPSessionManager:
        return
    if current is not StreamableHTTPSessionManager:
        # FastMCP changed how it builds the manager; don't clobber something
        # we don't recognise. The regression test will flag this on upgrade.
        logger.warning(
            "fastmcp.server.http.StreamableHTTPSessionManager is %r, not the MCP SDK "
            "class; session idle timeout NOT installed",
            current,
        )
        return
    fastmcp_http.StreamableHTTPSessionManager = IdleTimeoutStreamableHTTPSessionManager
