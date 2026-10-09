"""Standalone transport parity using real parser/registries and a fake Bot only."""
import asyncio
import builtins
import io
import json
import os
import socket
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest

from hermes_cli import plugins
from hermes_cli.plugins_loader import _plugin_home_scope
from hermes_cli.plugins_manifest import PluginManifest
from plugins.platforms.telegram.telegram_callbacks import TelegramCallbacksMixin
from tools import send_message_senders as senders

MARKER = "HERMES_TELEGRAM_BUTTONS_JSON:"


@pytest.mark.parametrize("enabled,data,expected", [
    (True, "cards:ok", True), (False, "cards:ok", False),
    (True, "asst:unclaimed", False), (True, "foreign:unclaimed", False),
])
def test_disk_profile_discovery_to_real_parser_and_sender(transport, tmp_path, enabled, data, expected):
    from hermes_constants import get_hermes_home

    home = get_hermes_home()
    assert home.is_relative_to(tmp_path)
    directory = home / "plugins" / "disk-card-fixture"
    directory.mkdir(parents=True)
    (directory / "plugin.yaml").write_text("name: disk-card-fixture\nversion: 1.0.0\n")
    (directory / "__init__.py").write_text(
        'def callback(ctx):\n    raise AssertionError("callbacks must not run during sends")\n'
        'def register(ctx):\n    ctx.register_telegram_callback_handler("cards:", callback)\n'
    )
    (home / "config.yaml").write_text(json.dumps({"plugins": {
        "enabled": ["disk-card-fixture"] if enabled else [], "disabled": [],
    }}))
    manager = plugins.get_plugin_manager()
    assert not manager._discovered
    result = send("Visible\n" + directive(data))
    assert result["success"]
    assert manager._discovered and manager.home_path == home.resolve()
    delivered = transport.send_message.await_args.kwargs
    assert delivered["text"] == "Visible"
    assert bool(delivered.get("reply_markup")) is expected
    if expected:
        assert delivered["reply_markup"].inline_keyboard[0][0].callback_data == data


@pytest.mark.parametrize("case", [
    "html", "html-parse", "format-unavailable", "partial-text", "thread-retry-fails",
    "parse-retry-fails", "missing-caption-retry-fails", "final-media-vanishes",
])
def test_card_fallbacks_never_turn_uncertain_delivery_into_success(
        transport, monkeypatch, tmp_path, case):
    load_owner(monkeypatch)
    body = "<b>Visible</b>" if case.startswith("html") else "Visible"
    kwargs = {"thread_id": "42"}
    if case == "html-parse":
        transport.send_message.side_effect = [BadRequest("can't parse entities"), NS(message_id=2)]
    elif case == "format-unavailable":
        from plugins.platforms.telegram.adapter import TelegramAdapter
        monkeypatch.setattr(TelegramAdapter, "format_message", lambda *args: (_ for _ in ()).throw(ValueError("format")))
    elif case == "partial-text":
        body = "word " * 2000
        transport.send_message.side_effect = [NS(message_id=1), RuntimeError("upload timed out")]
    elif case in {"thread-retry-fails", "parse-retry-fails", "missing-caption-retry-fails"}:
        first = "message thread not found" if case == "thread-retry-fails" else "can't parse entities"
        transport.send_message.side_effect = [BadRequest(first), RuntimeError("upload timed out")]
        if case == "missing-caption-retry-fails":
            kwargs["media_files"] = [(str(tmp_path / "missing.png"), False)]
    elif case == "final-media-vanishes":
        first, final = tmp_path / "first.png", tmp_path / "final.pdf"
        first.write_bytes(b"fixture")
        final.write_bytes(b"fixture")
        async def upload(**kwargs):
            final.unlink()
            return NS(message_id=1)
        transport.send_photo.side_effect = upload
        kwargs["media_files"] = [(str(first), False), (str(final), False)]
        body = ""
    result = send(body + "\n" + directive(), **kwargs)
    if case in {"html", "html-parse", "format-unavailable"}:
        assert result["success"]
        delivered = transport.send_message.await_args.kwargs
        assert delivered["reply_markup"]
        assert delivered["text"] == body
        if case == "html-parse":
            assert delivered["parse_mode"] is None
    else:
        assert "error" in result and "success" not in result
    assert all(MARKER not in str(call) for call in calls(transport))
    if case == "final-media-vanishes":
        assert not any(call.get("reply_markup") for call in calls(transport))
        transport.send_message.assert_not_awaited()
        transport.send_document.assert_not_awaited()


@pytest.mark.parametrize("body", ["Visible", "<b>Visible</b>"])
@pytest.mark.parametrize("route", ["text", "missing-media", "media"])
@pytest.mark.parametrize("rejection", [None, "can't parse entities", "message thread not found"])
@pytest.mark.parametrize("ambiguous", [
    "Bad Gateway (502)", "service unavailable (503)", "too many requests (429)",
    "can't parse entities", "message thread not found", "HTML response lost",
    "markdown response lost", "caption response lost", "upload timed out",
])
def test_ambiguous_control_outcomes_never_replay(
        transport, monkeypatch, tmp_path, body, route, rejection, ambiguous):
    _, callback = load_owner(monkeypatch)
    monkeypatch.setattr(senders.asyncio, "sleep", AsyncMock())
    kwargs = {"thread_id": "42"}
    method = transport.send_message
    if route != "text":
        path = tmp_path / "image.png"
        kwargs["media_files"] = [(str(path), False)]
        if route == "media":
            path.write_bytes(b"synthetic")
            method = transport.send_photo
    accepted = []
    attempts = []

    async def accept_then_lose_response(**sent):
        attempts.append(sent)
        if rejection and len(attempts) == 1:
            raise BadRequest(rejection)  # Definitively not accepted.
        accepted.append(sent)
        if len(accepted) == 1:
            raise RuntimeError(ambiguous)
        return NS(message_id=2)

    method.side_effect = accept_then_lose_response
    result = send(body + "\n" + directive(), **kwargs)
    assert len(accepted) == 1, {"accepted": len(accepted), "result": result}
    assert accepted[0]["reply_markup"]
    assert len(attempts) == (2 if rejection else 1)
    assert len(calls(transport)) == len(attempts)  # No cross-method replay either.
    assert "error" in result and "success" not in result
    assert all(MARKER not in str(sent) for sent in attempts)
    senders.asyncio.sleep.assert_not_awaited()
    callback.assert_not_called()


@pytest.mark.parametrize("body", ["Visible", "<b>Visible</b>"])
@pytest.mark.parametrize("route", ["text", "missing-media", "media"])
@pytest.mark.parametrize("controls", [False, True])
@pytest.mark.parametrize("failure", ["can't parse entities", "message thread not found", "Bad Gateway (502)"])
def test_definitive_card_fallbacks_and_ordinary_policy(
        transport, monkeypatch, tmp_path, body, route, controls, failure):
    if controls:
        load_owner(monkeypatch)
    monkeypatch.setattr(senders.asyncio, "sleep", AsyncMock())
    kwargs = {"thread_id": "42"}
    method = transport.send_message
    if route != "text":
        path = tmp_path / "image.png"
        kwargs["media_files"] = [(str(path), False)]
        if route == "media":
            path.write_bytes(b"synthetic")
            method = transport.send_photo
    transient = failure == "Bad Gateway (502)"
    error = BadRequest(failure) if controls and not transient else RuntimeError(failure)
    method.side_effect = [error, NS(message_id=50)]
    result = send(body + ("\n" + directive() if controls else ""), **kwargs)
    retry = not transient or (not controls and route != "media")
    attempts = method.await_args_list
    assert len(attempts) == (2 if retry else 1)
    assert len(calls(transport)) == len(attempts)
    assert all(bool(c.kwargs.get("reply_markup")) is controls for c in attempts)
    assert all(MARKER not in str(c.kwargs) for c in attempts)
    if retry:
        assert result["success"] and result["message_id"] == "50"
        assert attempts[-1].kwargs.get("caption", attempts[-1].kwargs.get("text")) == body
        assert attempts[-1].kwargs.get("reply_markup") == attempts[0].kwargs.get("reply_markup")
        if "parse" in failure:
            assert attempts[-1].kwargs.get("parse_mode") is None
        elif "thread" in failure:
            assert "message_thread_id" not in attempts[-1].kwargs
        else:
            assert attempts[-1].kwargs == attempts[0].kwargs
            senders.asyncio.sleep.assert_awaited_once()
    else:
        assert "error" in result and "success" not in result
    if not transient or controls or route == "media":
        senders.asyncio.sleep.assert_not_awaited()


def directive(data="fixture:ok"):
    return MARKER + json.dumps({"rows": [[{"text": "Confirm", "callback_data": data}]]})


@pytest.fixture
def transport(monkeypatch, tmp_path):
    def forbidden(*args, **kwargs):
        pytest.fail("network is forbidden")
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(socket.socket, "sendto", forbidden)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.chdir(tmp_path)
    # Profile/config discovery may only open disposable state, never live secrets.
    for module in (builtins, io):
        original = module.open
        def guarded_open(file, *args, _open=original, **kwargs):
            if isinstance(file, (str, bytes, os.PathLike)):
                path = Path(os.fsdecode(file)).resolve()
                if path.name in {".env", "config.yaml"}:
                    assert path.is_relative_to(tmp_path), f"non-disposable profile read: {path}"
            return _open(file, *args, **kwargs)
        monkeypatch.setattr(module, "open", guarded_open)
    bot = NS(**{f"send_{kind}": AsyncMock(return_value=NS(message_id=i))
                for i, kind in enumerate(("message", "photo", "video", "document", "voice", "audio"), 1)})
    monkeypatch.setattr(senders, "_telegram_bot", lambda token: bot)
    monkeypatch.setattr(plugins, "_plugin_manager", None)
    monkeypatch.setattr(plugins, "_plugin_managers_by_home", {})
    from plugins.platforms.telegram import telegram_callbacks
    root = Path(__file__).resolve().parents[2]
    for module in (senders, plugins, telegram_callbacks):
        assert Path(module.__file__).resolve().is_relative_to(root)
    yield bot
    for manager in set(plugins._plugin_managers_by_home.values()):
        manager.unload()


def load_owner(monkeypatch, prefix="fixture:"):
    manager = plugins.get_plugin_manager()
    callback = AsyncMock()
    monkeypatch.setattr(manager, "_load_entrypoint_module", lambda manifest: NS(
        register=lambda ctx: ctx.register_telegram_callback_handler(prefix, callback)))
    manager._load_plugin(PluginManifest(name="fixture", source="entrypoint", path="fixture"))
    manager._discovered = True
    return manager, callback


def calls(bot):
    return [call.kwargs for name, method in vars(bot).items() for call in method.await_args_list]


def send(message, **kwargs):
    return asyncio.run(senders._send_telegram("synthetic-token", "123", message, **kwargs))


@pytest.mark.parametrize("suffix", [
    directive(), directive("other:denied"), MARKER + "{", directive() + "\n" + directive(),
    directive("fixture:" + "é" * 40), MARKER + '{"rows":"bad"}',
])
def test_real_gateway_parser_parity(transport, monkeypatch, suffix):
    manager, callback = load_owner(monkeypatch)
    adapter = TelegramCallbacksMixin()
    adapter._plugin_callback_manager = manager
    message = "Please confirm\n" + suffix
    visible, markup = adapter._extract_telegram_inline_buttons(message)
    result = send(message)
    assert result["success"]
    sent = transport.send_message.await_args.kwargs
    assert sent["text"] == senders._telegram_format(visible)[0]
    assert sent.get("reply_markup") == markup
    assert MARKER not in sent["text"]
    callback.assert_not_called()


def test_no_marker_does_not_resolve_or_discover(transport, monkeypatch):
    def forbidden():
        pytest.fail("ordinary message must not discover plugins")
    monkeypatch.setattr(plugins, "get_plugin_manager", forbidden)
    assert send("ordinary message")["success"]
    assert "reply_markup" not in transport.send_message.await_args.kwargs


@pytest.mark.parametrize("state", ["unregistered", "discovery-error", "wrong-owner", "lookup-error"])
def test_fail_closed_owner(transport, monkeypatch, tmp_path, state):
    manager, callback = load_owner(monkeypatch)
    if state == "unregistered":
        manager.unload("fixture")
    elif state == "discovery-error":
        monkeypatch.setattr(manager, "discover_and_load", lambda: (_ for _ in ()).throw(RuntimeError("unavailable")))
    elif state == "wrong-owner":
        with _plugin_home_scope(tmp_path / "foreign"):
            foreign, _ = load_owner(monkeypatch)
        # Exercise the legacy single-slot adoption path: it must not grant authority.
        monkeypatch.setattr(plugins, "_plugin_managers_by_home", {})
        monkeypatch.setattr(plugins, "_plugin_manager", foreign)
    else:
        monkeypatch.setattr(plugins, "get_plugin_manager", lambda: (_ for _ in ()).throw(RuntimeError("unavailable")))
    assert send("Visible\n" + directive())["success"]
    sent = transport.send_message.await_args.kwargs
    assert sent["text"] == "Visible"
    assert sent.get("reply_markup") is None
    callback.assert_not_called()


def test_profile_switch_uses_only_own_registration(transport, monkeypatch, tmp_path):
    with _plugin_home_scope(tmp_path / "a"):
        a, callback_a = load_owner(monkeypatch, "alpha:")
    with _plugin_home_scope(tmp_path / "b"):
        b, callback_b = load_owner(monkeypatch, "beta:")
    for home, data, permitted in [(a.home_path, "alpha:ok", True), (b.home_path, "alpha:ok", False),
                                   (b.home_path, "beta:ok", True), (a.home_path, "beta:ok", False)]:
        with _plugin_home_scope(home):
            assert send("Visible\n" + directive(data))["success"]
            assert bool(transport.send_message.await_args.kwargs.get("reply_markup")) is permitted
    callback_a.assert_not_called()
    callback_b.assert_not_called()


def test_chunking_keyboard_once_on_final_text(transport, monkeypatch):
    load_owner(monkeypatch)
    assert send("word " * 2000 + "\n" + directive(), thread_id="42", disable_link_previews=True)["success"]
    sent = transport.send_message.await_args_list
    assert len(sent) > 1
    assert all(not c.kwargs.get("reply_markup") for c in sent[:-1])
    assert sent[-1].kwargs["reply_markup"]
    assert all(c.kwargs["message_thread_id"] == 42 and c.kwargs["disable_web_page_preview"] for c in sent)
    assert all(MARKER not in c.kwargs["text"] for c in sent)


@pytest.mark.parametrize("suffix,method", [(".png", "photo"), (".mp4", "video"), (".pdf", "document")])
@pytest.mark.parametrize("failure", [None, "can't parse entities", "message thread not found", "missing", "upload refused"])
def test_caption_and_fallback_preserve_words_keyboard(transport, monkeypatch, tmp_path, suffix, method, failure):
    load_owner(monkeypatch)
    media = tmp_path / ("media" + suffix)
    if failure != "missing":
        media.write_bytes(b"fixture")
    upload = getattr(transport, "send_" + method)
    if failure not in (None, "missing"):
        error = RuntimeError(failure) if failure == "upload refused" else BadRequest(failure)
        upload.side_effect = [error, NS(message_id=50)]
    result = send("Caption\n" + directive(), media_files=[(str(media), False)], thread_id="42")
    if failure == "upload refused":
        # Unknown delivery outcomes must not duplicate the caption/buttons via text.
        assert "error" in result
        upload.assert_awaited_once()
        transport.send_message.assert_not_awaited()
        return
    assert result["success"]
    if failure == "missing":
        delivered = transport.send_message.await_args.kwargs
        assert delivered["text"] == "Caption"
    else:
        transport.send_message.assert_not_awaited()
        delivered = upload.await_args.kwargs
        assert delivered["caption"] == "Caption"
    assert delivered["reply_markup"]
    assert MARKER not in str(delivered)
    if failure == "can't parse entities":
        assert delivered.get("parse_mode") is None
    if failure == "message thread not found":
        assert "message_thread_id" not in delivered


@pytest.mark.parametrize("failure", ["can't parse entities", "message thread not found"])
def test_text_fallback_keeps_keyboard(transport, monkeypatch, failure):
    load_owner(monkeypatch)
    transport.send_message.side_effect = [BadRequest(failure), NS(message_id=50)]
    assert send("Visible\n" + directive(), thread_id="42")["success"]
    attempts = transport.send_message.await_args_list
    assert len(attempts) == 2
    assert attempts[0].kwargs["reply_markup"] == attempts[1].kwargs["reply_markup"]
    if "thread" in failure:
        assert "message_thread_id" not in attempts[1].kwargs
    else:
        assert attempts[1].kwargs["parse_mode"] is None


def test_multi_media_not_lost_and_keyboard_not_duplicated(transport, monkeypatch, tmp_path):
    load_owner(monkeypatch)
    files = []
    for name in ("a.png", "b.pdf"):
        path = tmp_path / name
        path.write_bytes(b"fixture")
        files.append((str(path), False))
    assert send("Visible\n" + directive(), media_files=files)["success"]
    transport.send_photo.assert_awaited_once()
    transport.send_document.assert_awaited_once()
    assert len([c for c in calls(transport) if c.get("reply_markup")]) == 1
    assert transport.send_message.await_args.kwargs["reply_markup"]


def test_directive_only_never_sends_empty_text(transport, monkeypatch):
    load_owner(monkeypatch)
    result = send(directive())
    assert "error" in result
    assert calls(transport) == []


@pytest.mark.parametrize("enabled,disabled,expected", [(None, set(), False),
    ({"fixture"}, {"fixture"}, False), ({"fixture"}, set(), True)])
def test_real_discovery_gates_current_profile(transport, monkeypatch, enabled, disabled, expected):
    manager = plugins.get_plugin_manager()
    manifest = PluginManifest(name="fixture", source="entrypoint", path="fixture")
    callback = AsyncMock()
    monkeypatch.setattr(manager, "_collect_directory_manifests", lambda: [])
    monkeypatch.setattr(manager, "_scan_entry_points", lambda: [manifest])
    monkeypatch.setattr(plugins, "_get_enabled_plugins", lambda: enabled)
    monkeypatch.setattr(plugins, "_get_disabled_plugins", lambda: disabled)
    monkeypatch.setattr(manager, "_load_entrypoint_module", lambda manifest: NS(
        register=lambda ctx: ctx.register_telegram_callback_handler("fixture:", callback)))
    assert not manager._discovered
    assert send("Visible\n" + directive())["success"]
    assert manager._discovered
    assert bool(transport.send_message.await_args.kwargs.get("reply_markup")) is expected
    callback.assert_not_called()


def test_same_namespace_unload_does_not_borrow_foreign_owner(transport, monkeypatch, tmp_path):
    with _plugin_home_scope(tmp_path / "a"):
        a, callback_a = load_owner(monkeypatch)
    with _plugin_home_scope(tmp_path / "b"):
        b, callback_b = load_owner(monkeypatch)
    a.unload("fixture")
    for home, permitted in [(a.home_path, False), (b.home_path, True), (a.home_path, False)]:
        with _plugin_home_scope(home):
            assert send("Visible\n" + directive())["success"]
            assert bool(transport.send_message.await_args.kwargs.get("reply_markup")) is permitted
    callback_a.assert_not_called()
    callback_b.assert_not_called()


@pytest.mark.parametrize("text", [directive(), "long " * 1100 + "\n" + directive()])
def test_media_without_caption_and_long_text(transport, monkeypatch, tmp_path, text):
    load_owner(monkeypatch)
    media = tmp_path / "image.png"
    media.write_bytes(b"fixture")
    assert send(text, media_files=[(str(media), False)])["success"]
    photo = transport.send_photo.await_args.kwargs
    assert "caption" not in photo
    successful = calls(transport)
    assert len([c for c in successful if c.get("reply_markup")]) == 1
    if text == directive():
        assert photo["reply_markup"]
        transport.send_message.assert_not_awaited()
    else:
        assert transport.send_message.await_args.kwargs["reply_markup"]
        assert "reply_markup" not in photo


@pytest.mark.parametrize("first_state", ["sent", "missing", "failed"])
@pytest.mark.parametrize("final_state", ["sent", "missing", "failed"])
def test_media_only_keyboard_survives_final_attachment_loss(
        transport, monkeypatch, tmp_path, first_state, final_state):
    manager, callback = load_owner(monkeypatch)
    parser = TelegramCallbacksMixin()
    parser._plugin_callback_manager = manager
    visible, expected_markup = parser._extract_telegram_inline_buttons(directive())
    assert visible == "" and expected_markup is not None
    media = []
    uploads = [transport.send_photo, transport.send_document]
    states = [first_state, final_state]
    for name, state, upload in zip(("first.png", "final.pdf"), states, uploads):
        path = tmp_path / name
        if state != "missing":
            path.write_bytes(b"fixture")
        if state == "failed":
            upload.side_effect = RuntimeError("upload timed out")
        media.append((str(path), False))

    result = send(directive(), media_files=media, thread_id="42")
    transport.send_message.assert_not_awaited()
    attempted = [i for i, state in enumerate(states) if state != "missing"]
    confirmed = [i for i, state in enumerate(states) if state == "sent"]
    for i, upload in enumerate(uploads):
        if states[i] == "missing":
            upload.assert_not_awaited()
            continue
        upload.assert_awaited_once()
        sent = upload.await_args.kwargs
        assert sent["message_thread_id"] == 42
        assert "caption" not in sent
        # Controls belong on the final existing attachment, not a missing path.
        # An uncertain upload must produce failure, never replay controls.
        assert sent.get("reply_markup") == (expected_markup if i == attempted[-1] else None)
        assert MARKER not in str(sent)
    if confirmed:
        if "failed" in states:
            assert "error" in result and "success" not in result
        else:
            assert result["success"]
        assert result["message_id"] == str(uploads[confirmed[-1]].return_value.message_id)
    else:
        assert result["error"] == senders._NO_DELIVERABLE
        assert "success" not in result
    warnings = result.get("warnings", [])
    assert sum("Media file not found" in warning for warning in warnings) == states.count("missing")
    assert sum("Failed to send media" in warning for warning in warnings) == states.count("failed")
    uncertain_controls = bool(attempted and states[attempted[-1]] == "failed")
    assert any("Inline keyboard delivery unconfirmed" in warning for warning in warnings) is uncertain_controls
    # A failed control-bearing upload may already have reached Telegram: never
    # replay controls on another media or invent an empty/placeholder text send.
    assert sum(bool(c.get("reply_markup")) for c in calls(transport)) == bool(attempted)
    callback.assert_not_called()


@pytest.mark.parametrize("final_state", ["sent", "missing", "failed"])
@pytest.mark.parametrize("body", ["Visible", "word " * 2000])
def test_final_attachment_loss_keeps_controls_only_on_final_text(
        transport, monkeypatch, tmp_path, final_state, body):
    manager, callback = load_owner(monkeypatch)
    parser = TelegramCallbacksMixin()
    parser._plugin_callback_manager = manager
    message = body + "\n" + directive()
    visible, expected_markup = parser._extract_telegram_inline_buttons(message)
    from gateway.platforms.base import BasePlatformAdapter, utf16_len
    expected_chunks = BasePlatformAdapter.truncate_message(
        senders._telegram_format(visible)[0], 4096, len_fn=utf16_len)
    first = tmp_path / "first.png"
    final = tmp_path / "final.pdf"
    first.write_bytes(b"fixture")
    if final_state != "missing":
        final.write_bytes(b"fixture")
    if final_state == "failed":
        transport.send_document.side_effect = RuntimeError("upload timed out")
    result = send(message, media_files=[(str(first), False), (str(final), False)])
    if final_state == "failed":
        assert "error" in result and "success" not in result
    else:
        assert result["success"]
    sent_text = transport.send_message.await_args_list
    assert [c.kwargs["text"] for c in sent_text] == expected_chunks
    assert all(not c.kwargs.get("reply_markup") for c in sent_text[:-1])
    assert sent_text[-1].kwargs["reply_markup"] == expected_markup
    transport.send_photo.assert_awaited_once()
    assert "reply_markup" not in transport.send_photo.await_args.kwargs
    if final_state == "missing":
        transport.send_document.assert_not_awaited()
    else:
        transport.send_document.assert_awaited_once()
        assert "reply_markup" not in transport.send_document.await_args.kwargs
    assert sum(bool(c.get("reply_markup")) for c in calls(transport)) == 1
    assert not any("Inline keyboard delivery unconfirmed" in w for w in result.get("warnings", []))
    callback.assert_not_called()
