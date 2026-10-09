"""Manager-owned callback namespaces and source-owned callback execution scope."""
from contextlib import contextmanager
import inspect
import re

from hermes_cli.plugins_loader import _plugin_home_scope


@contextmanager
def plugin_callback_scope(manager):
    from agent.secret_scope import build_profile_secret_scope, set_secret_scope, reset_secret_scope
    with _plugin_home_scope(manager.home_path):
        token = set_secret_scope(build_profile_secret_scope(manager.home_path))
        try:
            yield
        finally:
            reset_secret_scope(token)


def context_active(context):
    manager = context._manager
    return (manager._platform_action_contexts.get(context.plugin_id) is context
            and getattr(manager._plugins.get(context.plugin_id), "enabled", False) is True)


def register_telegram_callback_handler(context, prefix, callback):
    manager = context._manager
    reserved = ("mp:", "mpg:", "mpv:", "mm:", "mc:", "mb", "mx", "mg:",
                "cp:", "ea:", "upd:", "gt:", "sc:", "cl:", "update_prompt:")
    if (not callable(callback) or not isinstance(prefix, str)
            or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_:-]{0,22}:", prefix)
            or prefix.startswith(reserved)):
        raise ValueError("Invalid or reserved Telegram callback namespace")
    with manager._authority_lock:
        if manager._platform_action_contexts.get(context.plugin_id) is not context:
            raise PermissionError("Callback registration requires a retained plugin context")
        for existing, _, _ in manager._telegram_callback_handlers:
            if prefix.startswith(existing) or existing.startswith(prefix):
                raise ValueError("Overlapping Telegram callback namespace")
        handle = None
        def active():
            return handle is not None and handle.active and context_active(context)
        async def dispatch(callback_context):
            if not active():
                return
            callback_context._active_check = active
            with plugin_callback_scope(manager):
                result = callback(callback_context)
                if inspect.isawaitable(result):
                    await result
        entry = (prefix, dispatch, context.plugin_id)
        def remove():
            manager._remove_identity(manager._telegram_callback_handlers, entry)
        manager._telegram_callback_handlers.append(entry)
        try:
            handle = context._track("telegram_callback_handler", prefix, remove)
        except BaseException:
            remove()
            raise
        return handle
