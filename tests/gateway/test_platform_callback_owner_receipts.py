"""Bounded transport-fake probes of callback owner, generation and exact receipts."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from gateway.config import Platform
from gateway.run_adapters import GatewayAdapterLifecycleMixin
from hermes_constants import get_hermes_home
from hermes_cli.plugins import PluginManager, PluginManifest
from hermes_cli.plugins_loader import _plugin_home_scope
from plugins.platforms.telegram.adapter import TelegramAdapter
from plugins.platforms.telegram.telegram_callbacks import TelegramPluginCallbackContext


def load(manager, monkeypatch, callback):
    monkeypatch.setattr(manager, "_load_entrypoint_module", lambda m: NS(
        register=lambda ctx: ctx.register_telegram_callback_handler("fixture:", callback)))
    manager._load_plugin(PluginManifest(name="fixture", source="entrypoint", path="fixture"))
    manager._discovered = True


def query():
    return NS(data="fixture:ok", from_user=NS(id=42, first_name="Actor"),
              message=NS(chat_id=-99, message_id=73, message_thread_id=4, chat=NS(type="supergroup")),
              answer=AsyncMock(), edit_message_reply_markup=AsyncMock(),
              edit_message_text=AsyncMock(return_value=NS(chat_id=-99, message_id=73)))


def adapter_for(manager, monkeypatch):
    adapter = object.__new__(TelegramAdapter)
    adapter._platform = Platform.TELEGRAM
    adapter._message_handler = None
    adapter._send_message_with_thread_fallback = AsyncMock()
    adapter.format_message = lambda text: text
    adapter._link_preview_kwargs = lambda: {}
    adapter._reply_to_mode = "off"
    adapter._thread_kwargs_for_send = lambda *a, **k: {}
    monkeypatch.setattr(adapter, "_plugin_callback_handlers", manager.get_telegram_callback_handlers)
    adapter.set_authorization_check(lambda *a, **k: True)
    return adapter


def test_transport_owner_registry_survives_ambient_profile_switch(tmp_path, monkeypatch):
    import hermes_cli.plugins as plugins
    monkeypatch.setattr(plugins, "_plugin_manager", None)
    monkeypatch.setattr(plugins, "_plugin_managers_by_home", {})
    seen, authorized = [], []
    managers = {}
    for name in ("a", "b"):
        home = tmp_path / name
        home.mkdir()
        with _plugin_home_scope(home):
            managers[name] = plugins.get_plugin_manager()
        async def callback(ctx, owner=name):
            seen.append((owner, get_hermes_home(), await ctx.replace_message_exact("confirmed")))
        load(managers[name], monkeypatch, callback)

    class Runner(GatewayAdapterLifecycleMixin):
        def _instantiate_adapter(self, platform, config):
            a = object.__new__(TelegramAdapter)
            a._platform = platform
            a._message_handler = None
            return a

        def _multiplex_on(self):
            return False

        def _is_user_authorized(self, source):
            authorized.append((source.profile, source.user_id, source.chat_id, source.thread_id))
            return source.profile == "a"

    runner = Runner()
    with _plugin_home_scope(managers["a"].home_path):
        adapter = runner._create_adapter(Platform.TELEGRAM, NS())
        adapter.set_authorization_check(runner._make_adapter_auth_check(Platform.TELEGRAM, profile_name="a"))
    with _plugin_home_scope(managers["b"].home_path):
        q = query()
        asyncio.run(adapter._handle_callback_query(NS(callback_query=q), None))
        assert get_hermes_home() == managers["b"].home_path
    assert authorized == [("a", "42", "-99", "4")]
    assert seen == [("a", managers["a"].home_path, {"chat_id": -99, "message_id": 73})]
    assert q.answer.await_count == q.edit_message_text.await_count == 1
    # Owner unload cannot fall back to B's identical namespace.
    managers["a"].unload("fixture")
    with _plugin_home_scope(managers["b"].home_path):
        assert adapter._plugin_callback_handlers() == []
    assert managers["b"].get_telegram_callback_handlers()


def test_unbound_or_failed_owner_registry_never_uses_ambient_manager(monkeypatch):
    import hermes_cli.plugins as plugins
    ambient_calls = []
    def forbidden():
        ambient_calls.append(True)
        raise AssertionError("ambient registry lookup")
    monkeypatch.setattr(plugins, "get_plugin_manager", forbidden)
    adapter = object.__new__(TelegramAdapter)
    assert adapter._plugin_callback_handlers() == []
    class Broken:
        def get_telegram_callback_handlers(self):
            raise RuntimeError("owner unavailable")
    adapter._plugin_callback_manager = Broken()
    assert adapter._plugin_callback_handlers() == []
    assert ambient_calls == []


def test_suspended_callback_and_retained_dispatch_are_revoked_on_reload(tmp_path, monkeypatch):
    manager = PluginManager(scope_key=str(tmp_path))
    adapter = adapter_for(manager, monkeypatch)
    receipts, refusals = [], []
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        async def old(ctx):
            entered.set()
            await release.wait()
            for operation in (lambda: ctx.replace_message_exact("late"), ctx.remove_keyboard,
                              lambda: ctx.send_reply("late")):
                with pytest.raises(PermissionError):
                    await operation()
                refusals.append(True)
        load(manager, monkeypatch, old)
        stale = manager.get_telegram_callback_handlers()[0][1]
        q = query()
        task = asyncio.create_task(adapter._handle_callback_query(NS(callback_query=q), None))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            manager.unload("fixture")
            async def fresh(ctx):
                receipts.append(await ctx.replace_message_exact("new"))
            load(manager, monkeypatch, fresh)
            release.set()
            await asyncio.wait_for(task, 3)
            await stale(TelegramPluginCallbackContext(adapter, query(), "fixture:ok"))
            assert refusals == [True, True, True]
            q.edit_message_text.assert_not_awaited()
            q.edit_message_reply_markup.assert_not_awaited()
            adapter._send_message_with_thread_fallback.assert_not_awaited()
            assert receipts == []
            fresh_query = query()
            await adapter._handle_callback_query(NS(callback_query=fresh_query), None)
            assert receipts == [{"chat_id": -99, "message_id": 73}]
            assert q.answer.await_count == fresh_query.answer.await_count == 1
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(scenario())


@pytest.mark.parametrize("revoke_at", [1, 2, None])
def test_unload_during_ordinary_edit_refuses_fallback_mutation(tmp_path, monkeypatch, revoke_at):
    manager = PluginManager(scope_key=str(tmp_path))
    adapter = adapter_for(manager, monkeypatch)
    refused = []
    async def callback(ctx):
        if revoke_at is None:
            await ctx.replace_message("ordinary")
        else:
            with pytest.raises(PermissionError):
                await ctx.replace_message("ordinary")
        refused.append(True)
    load(manager, monkeypatch, callback)
    q = query()
    async def edit(**kwargs):
        if q.edit_message_text.await_count == revoke_at:
            manager.unload("fixture")
        raise RuntimeError("edit failed")
    q.edit_message_text.side_effect = edit
    asyncio.run(adapter._handle_callback_query(NS(callback_query=q), None))
    assert refused == [True]
    assert q.edit_message_text.await_count == (revoke_at or 2)
    assert adapter._send_message_with_thread_fallback.await_count == (1 if revoke_at is None else 0)


@pytest.mark.parametrize("receipt,success", [
    (NS(chat_id=-99, message_id=73), True), (None, False), (True, False),
    (NS(chat_id=-98, message_id=73), False), (NS(chat_id=-99, message_id=74), False),
    (NS(chat_id="-99", message_id=73), False), (NS(chat_id=-99, message_id="73"), False),
    (NS(chat_id=-99, message_id=True), False), (NS(chat_id=True, message_id=73), False),
])
def test_exact_receipt_has_no_retry_or_new_send(receipt, success):
    adapter = object.__new__(TelegramAdapter)
    adapter._send_message_with_thread_fallback = AsyncMock()
    q = query()
    q.edit_message_text.return_value = receipt
    ctx = TelegramPluginCallbackContext(adapter, q, q.data)
    if success:
        assert asyncio.run(ctx.replace_message_exact("plain")) == {"chat_id": -99, "message_id": 73}
    else:
        with pytest.raises(RuntimeError):
            asyncio.run(ctx.replace_message_exact("plain"))
    q.edit_message_text.assert_awaited_once_with(text="plain", parse_mode=None, reply_markup=None)
    adapter._send_message_with_thread_fallback.assert_not_awaited()


@pytest.mark.parametrize("message,text", [
    (None, "plain"), (NS(chat_id=0, message_id=73), "plain"),
    (NS(chat_id=True, message_id=73), "plain"), (NS(chat_id=-99, message_id=0), "plain"),
    (NS(chat_id=-99, message_id=True), "plain"), (NS(chat_id="-99", message_id=73), "plain"),
    (NS(chat_id=-99, message_id=73), ""), (NS(chat_id=-99, message_id=73), "   "),
    (NS(chat_id=-99, message_id=73), "😀" * 1751),
])
def test_exact_refusal_precedes_transport(message, text):
    adapter = object.__new__(TelegramAdapter)
    q = query()
    q.message = message
    ctx = TelegramPluginCallbackContext(adapter, q, q.data)
    with pytest.raises(ValueError):
        asyncio.run(ctx.replace_message_exact(text))
    q.edit_message_text.assert_not_awaited()
