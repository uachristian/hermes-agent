"""Generic Telegram callback facade; receipt identity is provider-observed."""
from __future__ import annotations

import inspect
import json
import logging
from typing import Any, Dict, TYPE_CHECKING

if TYPE_CHECKING:
    from plugins.platforms.telegram.adapter import TelegramAdapter

logger = logging.getLogger(__name__)

class TelegramPluginCallbackContext:
    """Constrained host facade for plugin-owned Telegram button callbacks."""

    def __init__(self, adapter: "TelegramAdapter", query: Any, data: str):
        self._adapter = adapter
        self._query = query
        self._answered = False
        self.data = data
        message = getattr(query, "message", None)
        self.message_id = getattr(message, "message_id", None)
        self.chat_id = getattr(message, "chat_id", None)
        self.chat_type = getattr(getattr(message, "chat", None), "type", None)
        self.thread_id = getattr(message, "message_thread_id", None)
        user = getattr(query, "from_user", None)
        self.user_id = str(getattr(user, "id", ""))
        self.user_name = getattr(user, "first_name", None)

    async def answer(self, text: str) -> None:
        if not self._answered:
            self._answered = True  # an ambiguous acknowledgement must never be retried
            await self._query.answer(text=str(text or "")[:200])

    def _require_active(self):
        check = getattr(self, "_active_check", None)
        if check is not None and not check():
            raise PermissionError("Callback registration is no longer active")

    async def remove_keyboard(self) -> None:
        self._require_active()
        if getattr(self._query, "message", None):
            await self._query.edit_message_reply_markup(reply_markup=None)

    async def replace_message(
        self,
        text: str,
        *,
        fallback: str = "Action completed.",
    ) -> None:
        self._require_active()
        if not getattr(self._query, "message", None):
            return
        from telegram.constants import ParseMode

        visible, markup = self._adapter._extract_telegram_inline_buttons(text or "")
        visible = visible.strip() or fallback
        try:
            await self._query.edit_message_text(
                text=self._adapter.format_message(visible),
                parse_mode=getattr(ParseMode, "MARKDOWN_V2", None),
                reply_markup=markup,
            )
        except Exception:
            self._require_active()
            try:
                await self._query.edit_message_text(
                    text=visible,
                    parse_mode=None,
                    reply_markup=markup,
                )
            except Exception:
                self._require_active()
                await self._adapter._send_message_with_thread_fallback(
                    chat_id=self.chat_id,
                    text=visible,
                    reply_markup=markup,
                    message_thread_id=self.thread_id,
                )

    async def send_reply(self, text: str) -> None:
        self._require_active()
        if not text or self.chat_id is None:
            return
        from telegram.constants import ParseMode

        visible, markup = self._adapter._extract_telegram_inline_buttons(text[:6000])
        if not visible.strip():
            return
        kwargs: Dict[str, Any] = {
            "chat_id": int(self.chat_id),
            "text": self._adapter.format_message(visible[:3800]),
            "parse_mode": getattr(ParseMode, "MARKDOWN_V2", None),
            "reply_markup": markup,
            "reply_to_message_id": getattr(self._query.message, "message_id", None),
            **self._adapter._link_preview_kwargs(),
        }
        if self.thread_id is not None:
            kwargs.update(
                self._adapter._thread_kwargs_for_send(
                    str(self.chat_id),
                    str(self.thread_id),
                    {"thread_id": str(self.thread_id)},
                    reply_to_mode=self._adapter._reply_to_mode,
                )
            )
        await self._adapter._send_message_with_thread_fallback(**kwargs)

    async def replace_message_exact(self, text: str) -> Dict[str, int]:
        """One same-message edit with an exact receipt; never retry or send anew.

        Authority-bearing plugins must keep confirmation inactive until this
        method returns. An applied edit with a lost response remains an error.
        Existing replace_message fallback behavior is deliberately unchanged.
        """
        self._require_active()
        message = getattr(self._query, "message", None)
        chat_id = getattr(message, "chat_id", None)
        message_id = getattr(message, "message_id", None)
        if (type(chat_id) is not int or not chat_id or
                type(message_id) is not int or message_id <= 0):
            raise ValueError("Exact replacement requires an original message identity")
        if not isinstance(text, str) or not text:
            raise ValueError("Exact replacement requires text")
        visible, markup = self._adapter._extract_telegram_inline_buttons(text)
        visible = visible.strip()
        if not visible or len(visible.encode("utf-16-le")) // 2 > 3500:
            raise ValueError("Exact replacement must fit one bounded message")
        # Plain text avoids a format-error retry after an ambiguous edit.
        receipt = await self._query.edit_message_text(
            text=visible, parse_mode=None, reply_markup=markup,
        )
        actual_chat = getattr(receipt, "chat_id", None)
        actual_message = getattr(receipt, "message_id", None)
        if (type(actual_chat) is not int or type(actual_message) is not int or
                actual_chat != chat_id or actual_message != message_id):
            raise RuntimeError("Exact replacement receipt did not match original message")
        return {"chat_id": chat_id, "message_id": message_id}


class TelegramCallbacksMixin:
    def _plugin_callback_handlers(self):
        manager = getattr(self, "_plugin_callback_manager", None)
        if manager is None:
            return []  # No transport owner, no plugin authority; never borrow ambient state.
        try:
            manager.discover_and_load()
            return manager.get_telegram_callback_handlers()
        except Exception:
            logger.debug("Telegram callback discovery refused", exc_info=True)
            return []

    async def _try_plugin_callback(self, query, data):
        if not isinstance(data, str):
            return False
        match = next((cb for prefix, cb, owner in self._plugin_callback_handlers()
                      if data.startswith(prefix)), None)
        if match is None:
            return False
        ctx = TelegramPluginCallbackContext(self, query, data)
        try:
            if (not ctx.user_id or ctx.user_id == "None" or ctx.chat_id is None
                    or ctx.message_id is None or not self._is_callback_user_authorized(
                        ctx.user_id, chat_id=str(ctx.chat_id), chat_type=ctx.chat_type,
                        thread_id=str(ctx.thread_id) if ctx.thread_id is not None else None,
                        user_name=ctx.user_name)):
                await ctx.answer("You are not authorized to use this action.")
                return True
            # Host acknowledgement is attempted once, before plugin work can block or raise.
            await ctx.answer("")
            result = match(ctx)
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.exception("Telegram plugin callback failed")
        return True

    def _extract_telegram_inline_buttons(self, content):
        marker = "HERMES_TELEGRAM_BUTTONS_JSON:"
        visible, directives = [], []
        for line in (content or "").splitlines():
            if line.lstrip().startswith(marker):
                directives.append(line.lstrip()[len(marker):].strip())
            else:
                visible.append(line)
        if not directives:
            return content, None
        stripped = "\n".join(visible).strip()
        # Duplicate/malformed directives never grant a keyboard; all marker lines are hidden.
        if len(directives) != 1 or len(directives[0]) > 32768:
            return stripped, None
        try:
            payload = json.loads(directives[0])
            rows = payload.get("rows") if isinstance(payload, dict) else None
            if not isinstance(rows, list):
                return stripped, None
            allowed = tuple(p for p, _, _ in self._plugin_callback_handlers())
            rendered = []
            for row in rows[:24]:
                if not isinstance(row, list):
                    continue
                buttons = []
                for button in row[:4]:
                    if not isinstance(button, dict):
                        continue
                    label, data = button.get("text"), button.get("callback_data")
                    if not isinstance(label, str) or not isinstance(data, str):
                        continue
                    if not label.strip() or not data.startswith(allowed):
                        continue
                    if not 1 <= len(data.encode("utf-8")) <= 64:
                        continue
                    from telegram import InlineKeyboardButton

                    buttons.append(InlineKeyboardButton(label[:64].strip(), callback_data=data))
                if buttons:
                    rendered.append(buttons)
            if not rendered:
                return stripped, None
            from telegram import InlineKeyboardMarkup

            return stripped, InlineKeyboardMarkup(rendered)
        except (ImportError, ValueError, TypeError, UnicodeError):
            return stripped, None
