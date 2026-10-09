"""Retained generation, source-owned consent and honest provider results."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from hermes_cli.plugins import PluginManager, PluginManifest
from hermes_cli.platform_actions import PlatformActions
from hermes_cli.plugin_capabilities import _legacy_gate_set, CAPABILITY_REGISTRY


def test_public_facade_cannot_borrow_identity_and_legacy_grant_is_literal(monkeypatch):
    monkeypatch.setattr("hermes_cli.plugin_capabilities.plugin_capability_granted", lambda *a: True)
    a = NS(platform=NS(value="telegram"), is_connected=True, _set_reaction=AsyncMock(return_value=True))
    monkeypatch.setattr(PlatformActions, "_resolve_adapter", lambda *a: (a_adapter, None))
    a_adapter = a
    result = asyncio.run(PlatformActions("victim").add_reaction("telegram", "1", "2", "👍"))
    assert result["ok"] is False
    a._set_reaction.assert_not_awaited()
    for value in ["true", "false", 1, {}, [True]]:
        assert _legacy_gate_set({"allow_platform_actions": value}, CAPABILITY_REGISTRY["gateway.platform_actions"]) is False


def test_loaded_facade_revoked_before_unload_and_provider_none_is_failure(tmp_path, monkeypatch):
    manager = PluginManager(scope_key=str(tmp_path))
    contexts = []
    monkeypatch.setattr(manager, "_load_entrypoint_module", lambda m: NS(register=contexts.append))
    manifest = PluginManifest(name="fixture", source="entrypoint", path="fixture")
    manager._load_plugin(manifest)
    actions = contexts[-1].platform_actions
    adapter = NS(platform=NS(value="telegram"), is_connected=True, rename_dm_topic=AsyncMock(return_value=None))
    monkeypatch.setattr(PlatformActions, "_resolve_adapter", lambda *a: (adapter, None))
    monkeypatch.setattr("hermes_cli.plugin_capabilities.plugin_capability_granted", lambda *a: True)
    assert asyncio.run(actions.set_thread_title("telegram", "1", "2", "title"))["ok"] is False
    adapter.rename_dm_topic.return_value = True
    assert asyncio.run(actions.set_thread_title("telegram", "1", "2", "title"))["ok"] is True
    manager.unload("fixture")
    count = adapter.rename_dm_topic.await_count
    assert asyncio.run(actions.set_thread_title("telegram", "1", "2", "title"))["ok"] is False
    assert adapter.rename_dm_topic.await_count == count
    manager._load_plugin(manifest)
    assert contexts[-1] is not contexts[0]
    assert asyncio.run(contexts[-1].platform_actions.set_thread_title("telegram", "1", "2", "title"))["ok"] is True
