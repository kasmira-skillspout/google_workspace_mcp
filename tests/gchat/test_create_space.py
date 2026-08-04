"""
Unit tests for the opt-in Google Chat space management capability.

create_space and its chat.spaces.create scope are gated behind the
WORKSPACE_MCP_ENABLE_SPACE_MANAGEMENT environment variable, so these tests
cover both the gate-off (default) and gate-on behaviour.
"""

import importlib
import sys
import os

import pytest
from unittest.mock import Mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

import auth.scopes as scopes_module  # noqa: E402
from auth.scopes import (  # noqa: E402
    CHAT_SPACES_CREATE_SCOPE,
    CHAT_SPACES_SCOPE,
    SPACE_MANAGEMENT_ENV_VAR,
    get_scopes_for_tools,
    has_required_scopes,
    is_space_management_enabled,
)
from core.tool_registry import get_tool_components  # noqa: E402


def _current_server():
    """Resolve the live server object.

    core.server is reloaded by other tests in the suite, which replaces the
    module-level server instance, so it must be looked up lazily.
    """
    import core.server

    return core.server.server


def _unwrap(tool):
    """Unwrap a FunctionTool + decorator chain to the original async function."""
    fn = getattr(tool, "fn", tool)
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _reload_chat_tools():
    """Reload the chat tools module so the env gate is re-evaluated."""
    import gchat.chat_tools as chat_tools

    return importlib.reload(chat_tools)


@pytest.fixture
def space_management_off(monkeypatch):
    """Ensure the gate is off and the chat tools module reflects that."""
    monkeypatch.delenv(SPACE_MANAGEMENT_ENV_VAR, raising=False)
    module = _reload_chat_tools()
    yield module


@pytest.fixture
def space_management_on(monkeypatch):
    """Enable the gate, reload the chat tools, then restore the default state."""
    monkeypatch.setenv(SPACE_MANAGEMENT_ENV_VAR, "true")
    module = _reload_chat_tools()
    try:
        yield module
    finally:
        monkeypatch.delenv(SPACE_MANAGEMENT_ENV_VAR, raising=False)
        try:
            _current_server().local_provider.remove_tool("create_space")
        except Exception:
            pass
        _reload_chat_tools()


# ---------------------------------------------------------------------------
# Env gate parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "True", "yes", "YES", " yes "])
def test_gate_truthy_values(monkeypatch, value):
    monkeypatch.setenv(SPACE_MANAGEMENT_ENV_VAR, value)
    assert is_space_management_enabled() is True


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off", "on", "enabled"])
def test_gate_falsy_values(monkeypatch, value):
    monkeypatch.setenv(SPACE_MANAGEMENT_ENV_VAR, value)
    assert is_space_management_enabled() is False


def test_gate_defaults_off(monkeypatch):
    monkeypatch.delenv(SPACE_MANAGEMENT_ENV_VAR, raising=False)
    assert is_space_management_enabled() is False


# ---------------------------------------------------------------------------
# Scope assembly
# ---------------------------------------------------------------------------


def test_scope_not_requested_when_gate_off(monkeypatch):
    """Default deployments must NOT request chat.spaces.create."""
    monkeypatch.delenv(SPACE_MANAGEMENT_ENV_VAR, raising=False)
    assert CHAT_SPACES_CREATE_SCOPE not in get_scopes_for_tools(["chat"])
    assert CHAT_SPACES_CREATE_SCOPE not in get_scopes_for_tools()


def test_scope_requested_when_gate_on(monkeypatch):
    monkeypatch.setenv(SPACE_MANAGEMENT_ENV_VAR, "1")
    assert CHAT_SPACES_CREATE_SCOPE in get_scopes_for_tools(["chat"])
    assert CHAT_SPACES_CREATE_SCOPE in get_scopes_for_tools()


def test_scope_not_requested_for_other_services(monkeypatch):
    """The extra scope only applies when the chat service is enabled."""
    monkeypatch.setenv(SPACE_MANAGEMENT_ENV_VAR, "1")
    assert CHAT_SPACES_CREATE_SCOPE not in get_scopes_for_tools(["gmail", "drive"])


def test_scope_not_requested_in_read_only_mode(monkeypatch):
    """create_space is filtered out in read-only mode, so its scope is too."""
    monkeypatch.setenv(SPACE_MANAGEMENT_ENV_VAR, "1")
    monkeypatch.setattr(scopes_module, "_READ_ONLY_MODE", True)
    assert CHAT_SPACES_CREATE_SCOPE not in get_scopes_for_tools(["chat"])


def test_chat_spaces_scope_satisfies_create():
    """Users who already granted chat.spaces don't need to re-consent."""
    assert has_required_scopes([CHAT_SPACES_SCOPE], [CHAT_SPACES_CREATE_SCOPE])


# ---------------------------------------------------------------------------
# Tool registration
# ---------------------------------------------------------------------------


def test_tool_not_registered_when_gate_off(space_management_off):
    assert not hasattr(space_management_off, "create_space")
    assert "create_space" not in get_tool_components(_current_server())


def test_tool_registered_when_gate_on(space_management_on):
    assert hasattr(space_management_on, "create_space")
    tools = get_tool_components(_current_server())
    assert "create_space" in tools
    required = getattr(tools["create_space"].fn, "_required_google_scopes", [])
    assert required == [CHAT_SPACES_CREATE_SCOPE]


def test_existing_chat_tools_still_registered_when_gate_on(space_management_on):
    tools = get_tool_components(_current_server())
    for name in (
        "list_spaces",
        "get_messages",
        "send_message",
        "search_messages",
        "create_reaction",
        "download_chat_attachment",
    ):
        assert name in tools


# ---------------------------------------------------------------------------
# create_space behaviour
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_space_without_members_uses_spaces_create(space_management_on):
    """No members → plain spaces.create, never spaces.setup."""
    service = Mock()
    service.spaces().create().execute.return_value = {
        "name": "spaces/AAAA1234",
        "displayName": "Launch Team",
        "spaceType": "SPACE",
    }

    result = await _unwrap(space_management_on.create_space)(
        service=service,
        user_google_email="user@example.com",
        display_name="Launch Team",
        description="Launch coordination",
    )

    service.spaces().setup.assert_not_called()
    body = service.spaces().create.call_args.kwargs["body"]
    assert body["spaceType"] == "SPACE"
    assert body["displayName"] == "Launch Team"
    assert body["spaceDetails"] == {"description": "Launch coordination"}
    assert "externalUserAllowed" not in body

    assert "spaces/AAAA1234" in result
    assert "Launch Team" in result
    assert "https://chat.google.com/room/AAAA1234" in result


@pytest.mark.asyncio
async def test_create_space_with_members_uses_spaces_setup(space_management_on):
    """Members → spaces.setup, so only chat.spaces.create is needed."""
    service = Mock()
    service.spaces().setup().execute.return_value = {
        "name": "spaces/BBBB5678",
        "displayName": "Client Sync",
        "spaceType": "SPACE",
    }

    result = await _unwrap(space_management_on.create_space)(
        service=service,
        user_google_email="user@example.com",
        display_name="Client Sync",
        member_emails=["a@example.com", " b@example.com ", ""],
        external_user_allowed=True,
    )

    service.spaces().create.assert_not_called()
    body = service.spaces().setup.call_args.kwargs["body"]
    assert body["space"]["displayName"] == "Client Sync"
    assert body["space"]["externalUserAllowed"] is True
    assert body["memberships"] == [
        {"member": {"name": "users/a@example.com", "type": "HUMAN"}},
        {"member": {"name": "users/b@example.com", "type": "HUMAN"}},
    ]

    assert "spaces/BBBB5678" in result
    assert "a@example.com" in result and "b@example.com" in result


@pytest.mark.asyncio
async def test_create_space_prefers_api_space_uri(space_management_on):
    service = Mock()
    service.spaces().create().execute.return_value = {
        "name": "spaces/CCCC",
        "displayName": "Ops",
        "spaceUri": "https://chat.google.com/room/CCCC/abcdef",
    }

    result = await _unwrap(space_management_on.create_space)(
        service=service,
        user_google_email="user@example.com",
        display_name="Ops",
    )

    assert "https://chat.google.com/room/CCCC/abcdef" in result


@pytest.mark.asyncio
async def test_create_group_chat_requires_members(space_management_on):
    service = Mock()

    result = await _unwrap(space_management_on.create_space)(
        service=service,
        user_google_email="user@example.com",
        display_name="ignored",
        space_type="GROUP_CHAT",
    )

    assert "requires member_emails" in result
    service.spaces().create.assert_not_called()
    service.spaces().setup.assert_not_called()


@pytest.mark.asyncio
async def test_create_group_chat_omits_display_name(space_management_on):
    service = Mock()
    service.spaces().setup().execute.return_value = {
        "name": "spaces/DDDD",
        "spaceType": "GROUP_CHAT",
    }

    await _unwrap(space_management_on.create_space)(
        service=service,
        user_google_email="user@example.com",
        display_name="ignored",
        member_emails=["a@example.com"],
        space_type="group_chat",
    )

    body = service.spaces().setup.call_args.kwargs["body"]
    assert body["space"]["spaceType"] == "GROUP_CHAT"
    assert "displayName" not in body["space"]


@pytest.mark.asyncio
async def test_create_space_rejects_unknown_space_type(space_management_on):
    service = Mock()

    result = await _unwrap(space_management_on.create_space)(
        service=service,
        user_google_email="user@example.com",
        display_name="Nope",
        space_type="DIRECT_MESSAGE",
    )

    assert "Invalid space_type" in result
    service.spaces().create.assert_not_called()
    service.spaces().setup.assert_not_called()
