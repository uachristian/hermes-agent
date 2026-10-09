"""Callback and action-authority contracts exercised through real registration and adapter dispatch."""
import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from hermes_cli.plugins import PluginManager, PluginManifest
from plugins.platforms.telegram.adapter import TelegramAdapter


def load(manager, monkeypatch, register, name="fixture"):
    manifest = PluginManifest(name=name, source="entrypoint", path="fixture")
    monkeypatch.setattr(manager, "_load_entrypoint_module", lambda m: NS(register=register))
    manager._load_plugin(manifest)
    return manifest


def query(data="fixture:ok"):
    return NS(data=data, from_user=NS(id=42, first_name="Actor"),
              message=NS(chat_id=-99, message_id=73, message_thread_id=4, chat=NS(type="supergroup")),
              answer=AsyncMock(), edit_message_text=AsyncMock(return_value=NS(chat_id=-99, message_id=73)))


def test_registered_callback_authority_ack_receipt_and_rollback(tmp_path, monkeypatch):
    manager = PluginManager(scope_key=str(tmp_path))
    seen = []
    async def callback(ctx):
        seen.append((ctx.user_id, ctx.chat_id, ctx.message_id, ctx.data))
        await ctx.answer("plugin acknowledgement")
        await ctx.answer("duplicate")
        assert await ctx.replace_message_exact("plain") == {"chat_id": -99, "message_id": 73}
    load(manager, monkeypatch, lambda ctx: ctx.register_telegram_callback_handler("fixture:", callback))
    assert manager.get_telegram_callback_handlers()
    adapter = object.__new__(TelegramAdapter)
    monkeypatch.setattr(adapter, "_plugin_callback_handlers", manager.get_telegram_callback_handlers)
    monkeypatch.setattr(adapter, "_is_callback_user_authorized", lambda *a, **k: False)
    q = query()
    asyncio.run(adapter._handle_callback_query(NS(callback_query=q), None))
    assert not seen
    assert q.answer.await_count == 1
    monkeypatch.setattr(adapter, "_is_callback_user_authorized", lambda *a, **k: True)
    q = query()
    asyncio.run(adapter._handle_callback_query(NS(callback_query=q), None))
    assert seen == [("42", -99, 73, "fixture:ok")]
    assert q.answer.await_count == 1
    assert q.edit_message_text.await_args.kwargs["parse_mode"] is None
    manager.unload("fixture")
    assert not manager.get_telegram_callback_handlers()
    def broken(ctx):
        ctx.register_telegram_callback_handler("fixture:", callback)
        raise KeyboardInterrupt("register aborted")
    with pytest.raises(KeyboardInterrupt):
        load(manager, monkeypatch, broken)
    assert not manager.get_telegram_callback_handlers()


def test_exact_edit_and_keyboard_are_byte_exact_and_fail_closed(tmp_path, monkeypatch):
    from plugins.platforms.telegram.telegram_callbacks import TelegramPluginCallbackContext
    monkeypatch.setattr("telegram.InlineKeyboardButton",
                        lambda text, callback_data: NS(text=text, callback_data=callback_data))
    monkeypatch.setattr("telegram.InlineKeyboardMarkup",
                        lambda rows: NS(inline_keyboard=rows))
    manager = PluginManager(scope_key=str(tmp_path))
    load(manager, monkeypatch, lambda ctx: ctx.register_telegram_callback_handler("fixture:", lambda ctx: None))
    adapter = object.__new__(TelegramAdapter)
    monkeypatch.setattr(adapter, "_plugin_callback_handlers", manager.get_telegram_callback_handlers)
    marker = "HERMES_TELEGRAM_BUTTONS_JSON:"
    def content(data):
        return "Visible\n" + marker + json.dumps({"rows": [[{"text": "Go", "callback_data": data}]]})
    wire = "fixture:é "
    visible, markup = adapter._extract_telegram_inline_buttons(content(wire))
    assert visible == "Visible"
    assert markup.inline_keyboard[0][0].callback_data.encode() == wire.encode()
    for invalid in ["fixture:" + "é" * 40, 123, "unknown:ok"]:
        assert adapter._extract_telegram_inline_buttons(content(invalid)) == ("Visible", None)
    assert adapter._extract_telegram_inline_buttons(content(wire) + "\u2028" + marker + "bad") == ("Visible", None)
    for receipt in [True, NS(chat_id=-99, message_id=74), NS(chat_id=True, message_id=73)]:
        q = query(); q.edit_message_text.return_value = receipt
        with pytest.raises(RuntimeError):
            asyncio.run(TelegramPluginCallbackContext(adapter, q, q.data).replace_message_exact("plain"))
        assert q.edit_message_text.await_count == 1
    q = query(); q.edit_message_text.side_effect = TimeoutError("ambiguous")
    with pytest.raises(TimeoutError):
        asyncio.run(TelegramPluginCallbackContext(adapter, q, q.data).replace_message_exact("plain"))
    assert q.edit_message_text.await_count == 1
