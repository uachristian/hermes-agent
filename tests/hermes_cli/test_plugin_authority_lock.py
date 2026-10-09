"""Plugin authority maps use a dedicated lock; synthetic plugins and homes only."""
import threading
import time
from types import SimpleNamespace as NS

import pytest

from hermes_cli import plugins_loader
from hermes_cli.plugins import PluginManager, PluginManifest


@pytest.fixture
def manager(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    created = PluginManager(scope_key=str(tmp_path / "profile"))
    yield created
    created.unload()


def load(manager, monkeypatch, register, name="fixture"):
    manifest = PluginManifest(name=name, source="entrypoint", path="fixture")
    monkeypatch.setattr(manager, "_load_entrypoint_module", lambda m: NS(register=register))
    manager._load_plugin(manifest)
    return manifest


def test_callback_registration_in_register_does_not_wait_for_discovery_lock(manager, monkeypatch):
    # register() runs on the load-deadline worker while the loading thread holds _discovery_lock
    # and joins it; callback registration must not need that lock.
    monkeypatch.setattr(plugins_loader, "_resolve_plugin_load_timeout", lambda: 3.0)
    seen = {}

    def register(ctx):
        seen["thread"] = threading.current_thread().name
        ctx.register_telegram_callback_handler("fixture:", lambda _ctx: None)

    started = time.monotonic()
    manifest = load(manager, monkeypatch, register)
    elapsed = time.monotonic() - started
    assert seen["thread"].startswith("plugin-load:"), "register() must run on the deadline worker"
    loaded = manager._plugins[manifest.name]
    assert loaded.enabled, loaded.error
    assert elapsed < 2.0
    assert [prefix for prefix, _, _ in manager.get_telegram_callback_handlers()] == ["fixture:"]


class _RacingLock:
    """Authority RLock proxy: the first acquisition after ``arm`` first lets the retained
    context register at runtime, i.e. a plugin thread wins the race right before unload."""

    def __init__(self, lock):
        self._lock, self.late = lock, None

    def __enter__(self):
        late, self.late = self.late, None
        if late is not None:
            with self._lock:
                late()
        return self._lock.__enter__()

    def __exit__(self, *exc):
        return self._lock.__exit__(*exc)


@pytest.mark.parametrize("scope", ["targeted", "unload-all"])
def test_runtime_registration_racing_unload_leaves_no_zombie(manager, monkeypatch, scope):
    retained = {}
    manifest = load(manager, monkeypatch, lambda ctx: retained.setdefault("ctx", ctx))
    context = retained.pop("ctx")
    racing = _RacingLock(manager._authority_lock)
    manager._authority_lock = racing
    prefix = "zombie:"

    def late():
        context.register_telegram_callback_handler(prefix, lambda _ctx: None)

    racing.late = late
    manager.unload(None if scope == "unload-all" else manifest.name)
    assert racing.late is None, "the race window was exercised"
    assert not manager._telegram_callback_handlers
    with pytest.raises(PermissionError):
        context.register_telegram_callback_handler("other:", lambda _ctx: None)
    # A reload is a new generation; the old zombie namespace must not block it.
    load(manager, monkeypatch, lambda ctx: retained.setdefault("ctx", ctx))
    retained.pop("ctx").register_telegram_callback_handler(prefix, lambda _ctx: None)
    assert [p for p, _, _ in manager.get_telegram_callback_handlers()] == [prefix]
    manager.unload()
    assert not manager._telegram_callback_handlers
