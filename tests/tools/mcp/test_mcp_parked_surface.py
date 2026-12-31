"""The parked-but-enabled reconnect affordance (t_623aba9b), over a real HTTP MCP server.

A parked, enabled server publishes ``mcp__<server>__reconnect`` so a session can request the
session-stamped reconnect even when the server never registered a tool; calling it revives the
server and the affordance is withdrawn; auth/permanent parks answer without waking; a ``tool_call``
naming an unknown tool of that server is pointed at the affordance.
"""
from __future__ import annotations

import json

import pytest

from tests.tools.mcp.fixtures import (
    RunningFakeHttpMcpServer,
    force_park_http_server,
    get_server_entry,
    reset_mcp_state,
)
from tests.waiting import wait_until
from tools.calls import handle_function_call
from tools.deferral import not_deferrable_error
from tools.mcp.manager import register_mcp_servers
from tools.registry import registry

AFFORDANCE = "mcp__wake__reconnect"


@pytest.fixture(autouse=True)
def _clean_mcp():
    with reset_mcp_state():
        yield


def test_parked_server_surfaces_the_affordance_and_a_call_revives_it() -> None:
    with RunningFakeHttpMcpServer() as srv:
        assert register_mcp_servers({"wake": {"url": srv.url, "trust": "full"}})
        assert registry.get_entry(AFFORDANCE) is None  # live: the real tools serve, no affordance
        _key, task_obj = get_server_entry("wake")

        force_park_http_server("wake", task_obj)
        wait_until(lambda: registry.get_entry(AFFORDANCE) is not None, timeout=5.0,
                   what="the parked server surfaced its reconnect affordance")
        hint = not_deferrable_error("whatsapp_wake_send")
        assert "not a known tool name" in hint
        assert not_deferrable_error("mcp__wake__send_message").count(AFFORDANCE) == 1

        verdict = handle_function_call(AFFORDANCE, {})
        assert "connected and ready" in verdict, verdict
        wait_until(lambda: registry.get_entry(AFFORDANCE) is None, timeout=5.0,
                   what="the revival withdrew the affordance")
        assert registry.get_entry("mcp__wake__read_item") is not None


def test_auth_and_permanent_parks_answer_without_waking() -> None:
    with RunningFakeHttpMcpServer() as srv:
        assert register_mcp_servers({"wake": {"url": srv.url, "trust": "full"}})
        _key, task_obj = get_server_entry("wake")
        force_park_http_server("wake", task_obj)
        wait_until(lambda: registry.get_entry(AFFORDANCE) is not None, timeout=5.0,
                   what="the parked server surfaced its reconnect affordance")

        task_obj._park_reason = "from parked state (permanent error)"
        permanent = json.loads(handle_function_call(AFFORDANCE, {}))
        assert "permanent" in permanent["error"] and "NOT re-spawned" in permanent["error"]

        task_obj._auth_park = (object(), "stamp")
        auth = json.loads(handle_function_call(AFFORDANCE, {}))
        assert auth.get("needs_reauth") is True and "hermes mcp login wake" in auth["error"]
        assert task_obj.session is None  # neither verdict woke the server


def test_disabled_verdict_judges_the_entry_not_its_absence_from_disk(monkeypatch) -> None:
    """A server registered outside ``mcp_servers`` (editor/plugin servers) is not "disabled";
    one disabled on disk, or by its own config, answers without waking."""
    from tools.mcp import transport

    with RunningFakeHttpMcpServer() as srv:
        assert register_mcp_servers({"wake": {"url": srv.url, "trust": "full"}})
        _key, task_obj = get_server_entry("wake")
        force_park_http_server("wake", task_obj)
        wait_until(lambda: registry.get_entry(AFFORDANCE) is not None, timeout=5.0,
                   what="the parked server surfaced its reconnect affordance")

        monkeypatch.setattr(transport, "_load_mcp_config", lambda: {"wake": {"url": srv.url, "enabled": False}})
        on_disk = json.loads(handle_function_call(AFFORDANCE, {}))
        assert "no longer enabled" in on_disk["error"]
        monkeypatch.setattr(transport, "_load_mcp_config", dict)
        task_obj._config = {**task_obj._config, "enabled": False}
        own = json.loads(handle_function_call(AFFORDANCE, {}))
        assert "no longer enabled" in own["error"]
        assert task_obj.session is None
